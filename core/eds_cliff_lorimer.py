"""
Cuantificación EDS-TEM (Cliff-Lorimer) con deconvolución por modelo de HyperSpy.

Flujo (criterio de operador):
  1. Para cada elemento se ajustan sus familias K, L, M. Dentro de cada familia
     las líneas secundarias (Kb, Lb3, Ll...) se atan a la línea alfa con los
     pesos relativos de eXSpy: un único parámetro libre por familia.
  2. Se elige, por elemento, la familia cuya línea alfa (Ka, La o Ma) tiene la
     mayor área ajustada ENTRE LAS QUE TIENEN k-factor en el diccionario.
  3. Cliff-Lorimer con el k-factor de ESA línea (Fe_Ka y Fe_La son distintos):
         C_i / C_ref = k_i,ref * I_i / I_ref      (k_ref,ref = 1, ref = Si)
     => C_i  proporcional a  k_i * I_i, normalizado a 100 %.
"""
import logging
import re
import warnings
from collections import OrderedDict

import numpy as np
import hyperspy.api as hs

try:
    from exspy.material import elements as _ELEMENTS_DB
except Exception:  # pragma: no cover
    from exspy.misc.elements import elements_db as _ELEMENTS_DB

Gaussian = hs.model.components1D.Gaussian
Polynomial = hs.model.components1D.Polynomial

_log = logging.getLogger(__name__)
_FWHM_TO_SIGMA = 1.0 / (2.0 * np.sqrt(2.0 * np.log(2.0)))
_MN_KA_KEV = 5.8987


# --------------------------------------------------------------------------- #
# k-factors
# --------------------------------------------------------------------------- #
_KF_RE = re.compile(
    r"^([A-Z][a-z]?)"                                   # elemento
    r"(?:[\s_\-\.:,;]*([KLMklm](?:[abAB\u03b1\u03b2]\d?)?))?"  # línea (opcional)
    r"[\s,;=:\t]+"
    r"([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*$"            # valor
)


def _norm_line(raw):
    if raw is None:
        return "Ka"
    raw = raw.replace("\u03b1", "a").replace("\u03b2", "b")
    raw = raw[0].upper() + raw[1:].lower()
    return raw + "a" if len(raw) == 1 else raw


def load_kfactors(path):
    """
    Lee kfactors.txt -> {'Fe_Ka': 1.23, 'Fe_La': 3.4, 'Si_Ka': 1.0, ...}

    Formatos admitidos (una entrada por línea, '#' comenta):
        Fe Ka 1.23      Fe_Ka 1.23      Fe,Ka,1.23      Fe Ka = 1.23
        Fe 1.23         (sin línea => se asume Ka)
    Las líneas que no se puedan interpretar se avisan con su número.
    """
    kf = {}
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        for n, line in enumerate(fh, 1):
            txt = line.split("#")[0].strip()
            if not txt:
                continue
            m = _KF_RE.match(txt)
            if not m:
                _log.warning("kfactors: línea %d no interpretable: %r", n, line.strip())
                continue
            el, ln, val = m.group(1), _norm_line(m.group(2)), float(m.group(3))
            kf[f"{el}_{ln}"] = val
    if not kf:
        raise ValueError(f"No se pudo leer ningún k-factor de {path}.")
    return kf


# --------------------------------------------------------------------------- #
# Utilidades de base de datos / detector
# --------------------------------------------------------------------------- #
def _fwhm_at_energy(energy_kev, fwhm_mnka_ev):
    v = 2.5 * (energy_kev - _MN_KA_KEV) * 1000.0 + fwhm_mnka_ev ** 2
    return np.sqrt(max(v, 1.0)) / 1000.0


def _get_xray_lines(symbol):
    raw = _ELEMENTS_DB.get_item(f"{symbol}.Atomic_properties.Xray_lines").as_dictionary()
    out = {}
    for name, p in raw.items():
        try:
            out[name] = (float(p.get("energy (keV)", p.get("energy_keV"))), float(p["weight"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not out:
        raise KeyError(f"Sin líneas de rayos X para '{symbol}'.")
    return out


def _atomic_weight(symbol):
    return float(_ELEMENTS_DB.get_item(f"{symbol}.General_properties.atomic_weight"))


# --------------------------------------------------------------------------- #
# Función principal
# --------------------------------------------------------------------------- #
def perform_eds_deconvolution(
    signal,
    elements_list,
    beam_energy,
    kfactors,
    plot=False,
    ax=None,
    lines=None,
    energy_range=None,
    energy_resolution_mnka=None,
    return_model=False,
):
    """
    Deconvoluciona un espectro EDS-TEM y cuantifica por Cliff-Lorimer.

    Parámetros
    ----------
    signal : EDSTEMSpectrum con UN solo espectro (si es un mapa: signal.sum()).
    elements_list : ["Fe", "Si", ...]
    beam_energy : keV. Solo se usan líneas con E < beam_energy/2.
    kfactors : ruta a kfactors.txt o dict {'Fe_Ka': 1.2, 'Fe_La': 3.4, ...}
               Convención: k_{A,Si}, con C_A/C_Si = k * I_A/I_Si (Si_Ka = 1).
    plot : dibuja datos, ajuste, fondo y la gaussiana de cada pico usado.
    ax : eje matplotlib opcional (p. ej. para incrustar en Tkinter).
    lines : fuerza la línea de un elemento, p. ej. {"Fe": "La"}.
    energy_range : (emin, emax) en keV. Por defecto (0.2, beam_energy).
    energy_resolution_mnka : eV en Mn Ka (por defecto metadata o 130 eV).
    return_model : si True devuelve (resultado, modelo).

    Devuelve
    --------
    dict {elemento: {"line", "energy_keV", "area", "k", "wt%", "at%", "note"}}
    "area" es la intensidad (cuentas) de la línea alfa usada. Los elementos sin
    k-factor disponible o sin señal quedan con wt%/at% = None y una nota.
    """
    # ---------------- validaciones ---------------- #
    if signal.axes_manager.signal_dimension != 1:
        raise ValueError("La señal debe ser un espectro (1 eje de señal).")
    if signal.axes_manager.navigation_size > 1:
        raise ValueError("Se esperaba un único espectro; usa signal.sum() en mapas.")
    if beam_energy is None or beam_energy <= 0:
        raise ValueError("beam_energy debe ser > 0 (keV).")
    if not elements_list:
        raise ValueError("elements_list está vacía.")
    if isinstance(kfactors, (str, bytes)) or hasattr(kfactors, "__fspath__"):
        kfactors = load_kfactors(kfactors)
    kfactors = dict(kfactors)
    lines = {str(k).capitalize(): v for k, v in (lines or {}).items()}

    axis = signal.axes_manager.signal_axes[0]
    if str(axis.units).strip().lower() == "ev":
        raise ValueError("El eje de energía está en eV; conviértelo a keV.")
    scale = float(axis.scale)
    binned = bool(getattr(axis, "is_binned", False))
    func_factor = scale if binned else 1.0        # factor aplicado a function(x)
    area_factor = 1.0 if binned else 1.0 / scale  # A -> cuentas

    if energy_resolution_mnka is None:
        try:
            energy_resolution_mnka = float(
                signal.metadata.Acquisition_instrument.TEM.Detector.EDS.energy_resolution_MnKa
            )
        except Exception:
            energy_resolution_mnka = 130.0

    e_lo, e_hi = energy_range if energy_range else (0.2, beam_energy)
    e_lo, e_hi = max(e_lo, float(axis.low_value)), min(e_hi, float(axis.high_value))
    if e_lo >= e_hi:
        raise ValueError("Rango de ajuste vacío.")
    max_line_energy = beam_energy / 2.0

    # ---------------- registro por elemento ---------------- #
    # elements[el]["families"][fam] = {"alpha", "lines": [...], "main": comp, ...}
    elements = OrderedDict()
    for raw in elements_list:
        sym = str(raw).strip().capitalize()
        try:
            xl = _get_xray_lines(sym)
        except Exception as exc:
            _log.warning("Elemento '%s' omitido: %s", sym, exc)
            continue
        fams = OrderedDict()
        for name, (e, w) in xl.items():
            if w > 0 and np.isfinite(e) and e < max_line_energy and e_lo <= e <= e_hi:
                fams.setdefault(name[0], []).append({"name": name, "energy": e, "weight": w})
        elements[sym] = {"families": fams}
    if not any(el["families"] for el in elements.values()):
        raise ValueError("No hay líneas válidas (revisa elementos, beam_energy y rango).")

    # ---------------- modelo ---------------- #
    if hasattr(signal, "set_microscope_parameters"):
        try:
            signal._get_beam_energy()
        except Exception:
            signal.set_microscope_parameters(beam_energy=beam_energy)
    try:
        m = signal.create_model(auto_background=False, auto_add_lines=False)
    except TypeError:
        m = signal.create_model()
    m.set_signal_range(e_lo, e_hi)

    data = np.asarray(signal.data, dtype=float)
    in_rng = (axis.axis >= e_lo) & (axis.axis <= e_hi)
    floor = float(np.median(data[in_rng])) if in_rng.any() else 0.0

    bg = Polynomial(order=1)
    bg.a0.value, bg.a1.value = floor, 0.0
    bg.name = "background"
    m.append(bg)

    for sym, el in elements.items():
        for fam, flines in el["families"].items():
            names = [l["name"] for l in flines]
            alpha = f"{fam}a" if f"{fam}a" in names else max(flines, key=lambda l: l["weight"])["name"]
            flines.sort(key=lambda l: (l["name"] != alpha, -l["weight"]))   # alfa primero
            w_alpha = flines[0]["weight"]
            main = None
            for ln in flines:
                g = Gaussian()
                g.name = f"{sym}_{ln['name']}"
                g.centre.value, g.centre.free = ln["energy"], False
                sig = _fwhm_at_energy(ln["energy"], energy_resolution_mnka) * _FWHM_TO_SIGMA
                g.sigma.value, g.sigma.free = sig, False
                if main is None:
                    main = g
                    idx = axis.value2index(ln["energy"])
                    wd = max(2, int(round(2 * sig / scale)))
                    lo, hi = max(idx - wd, 0), min(idx + wd + 1, len(data))
                    h = max(float(data[lo:hi].max()) - floor, 0.0)
                    g.A.value = max(h * sig * np.sqrt(2 * np.pi) / func_factor, 1e-3)
                    g.A.bmin = 0.0
                    ln["ratio"] = 1.0
                else:
                    ln["ratio"] = ln["weight"] / w_alpha
                    g.A.twin = main.A
                    g.A.twin_function_expr = f"{ln['ratio']!r}*x"
                    g.A.twin_inverse_function_expr = f"x/{ln['ratio']!r}"
                ln["comp"] = g
                m.append(g)
            el["families"][fam] = {"alpha": alpha, "lines": flines, "main": main}

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            m.fit(optimizer="trf", bounded=True)
    except Exception as exc:
        raise RuntimeError(f"Falló el ajuste EDS: {exc}") from exc

    # ---------------- intensidad y k-factor por familia ---------------- #
    for sym, el in elements.items():
        for fam, fd in el["families"].items():
            fd["area"] = float(fd["main"].A.value) * area_factor
            fd["k"] = kfactors.get(f"{sym}_{fd['alpha']}")
            for ln in fd["lines"]:
                ln["area"] = fd["area"] * ln["ratio"]

    # ---------------- selección de la línea de cada elemento ---------------- #
    for sym, el in elements.items():
        el.update({"selected": None, "line": None, "energy_keV": None, "area": None,
                   "k": None, "wt%": None, "at%": None, "note": ""})
        fams = el["families"]
        if not fams:
            el["note"] = "Sin líneas dentro del rango/sobretensión."
            continue
        forced = lines.get(sym)
        if forced:
            cand = [f for f, fd in fams.items() if fd["alpha"] == forced]
            if not cand:
                raise ValueError(f"{sym}: línea forzada '{forced}' no disponible.")
            if f"{sym}_{forced}" not in kfactors:
                raise ValueError(f"{sym}: no hay k-factor para {sym}_{forced}.")
        else:
            cand = [f for f, fd in fams.items() if fd["k"] is not None]
        pool = cand if cand else list(fams)
        best = max(pool, key=lambda f: fams[f]["area"])
        fd = fams[best]
        el["line"] = fd["alpha"]
        el["energy_keV"] = fd["lines"][0]["energy"]
        el["area"] = fd["area"]
        if cand:
            el["selected"], el["k"] = best, float(fd["k"])
        else:
            el["note"] = "Sin k-factor para las líneas disponibles; no cuantificado."

    # ---------------- Cliff-Lorimer ---------------- #
    # C_i ∝ k_i * I_i  (k referido a Si_Ka = 1), normalizado a 100 %
    quant = [s_ for s_, el in elements.items() if el["selected"]]
    total = sum(elements[s_]["k"] * elements[s_]["area"] for s_ in quant)
    if total <= 0:
        raise RuntimeError("Las intensidades ajustadas son nulas; no se puede cuantificar.")
    for s_ in quant:
        elements[s_]["wt%"] = 100.0 * elements[s_]["k"] * elements[s_]["area"] / total
    mtot = sum(elements[s_]["wt%"] / _atomic_weight(s_) for s_ in quant)
    for s_ in quant:
        elements[s_]["at%"] = 100.0 * (elements[s_]["wt%"] / _atomic_weight(s_)) / mtot
        if elements[s_]["area"] <= 0:
            elements[s_]["note"] = "Área ajustada nula."

    if plot:
        _plot_result(signal, axis, bg, elements, func_factor, ax)

    # resultado "limpio" (sin objetos de HyperSpy)
    result = OrderedDict()
    for sym, el in elements.items():
        sel = el["selected"]
        xray_lines = {}
        if sel:
            for ln in el["families"][sel]["lines"]:
                xray_lines[f"{sym}_{ln['name']}"] = {
                    "energy_keV": ln["energy"], "weight": ln["weight"], "area": ln["area"]}
        result[sym] = {
            "line": el["line"], "energy_keV": el["energy_keV"], "area": el["area"],
            "k": el["k"], "wt%": el["wt%"], "at%": el["at%"], "note": el["note"],
            "xray_lines": xray_lines,   # línea alfa + satélites atados de la familia usada
            "families": {f: {"alpha": fd["alpha"], "area": fd["area"], "k": fd["k"]}
                         for f, fd in el["families"].items()},
        }
    return (dict(result), m) if return_model else dict(result)


# --------------------------------------------------------------------------- #
# Gráfica
# --------------------------------------------------------------------------- #
def _plot_result(signal, axis, bg, elements, func_factor, ax=None):
    import matplotlib.pyplot as plt

    if ax is None:
        _, ax = plt.subplots(figsize=(10, 5.5))
    x = axis.axis
    y_obs = np.asarray(signal.data, dtype=float)
    y_bg = np.asarray(bg.function(x), dtype=float) * func_factor

    def curve(g):
        return y_bg + np.asarray(g.function(x), dtype=float) * func_factor

    total = y_bg.copy()
    for el in elements.values():
        for fd in el["families"].values():
            for ln in fd["lines"]:
                total += curve(ln["comp"]) - y_bg

    ax.plot(x, y_obs, color="0.65", lw=1, label="Datos")
    ax.plot(x, total, "k", lw=1.1, label="Ajuste total")
    ax.plot(x, y_bg, "--", color="0.5", lw=0.9, label="Fondo")

    ymax = float(np.max(y_obs)) if len(y_obs) else 1.0
    quantified = [(s_, el) for s_, el in elements.items() if el["selected"]]
    for sym, el in elements.items():                 # familias no usadas: gris
        for fam, fd in el["families"].items():
            if el["selected"] != fam:
                for ln in fd["lines"]:
                    ax.plot(x, curve(ln["comp"]), color="0.75", lw=0.7, ls=":")
    for i, (sym, el) in enumerate(quantified):
        color = f"C{i}"
        fd = el["families"][el["selected"]]
        for ln in fd["lines"]:
            yg = curve(ln["comp"])
            if ln["name"] == fd["alpha"]:            # pico usado en la cuantificación
                ax.fill_between(x, y_bg, yg, color=color, alpha=0.45,
                                label=f"{sym} {ln['name']} ({ln['energy']:.3f} keV)")
                ax.plot(x, yg, color=color, lw=1)
                ax.annotate(f"{sym} {ln['name']}", (ln["energy"], float(yg.max())),
                            xytext=(0, 6), textcoords="offset points",
                            ha="center", fontsize=8, color=color)
            else:                                    # satélites atados
                ax.plot(x, yg, color=color, lw=0.7, ls="--")
    ax.set_xlim(x[0], x[-1])
    ax.set_ylim(top=ymax * 1.12)
    ax.set_xlabel("Energía (keV)")
    ax.set_ylabel("Cuentas")
    ax.legend(ncol=2, fontsize=8)
    if ax.figure.canvas is not None:
        ax.figure.canvas.draw_idle()


def to_exspy_quantification(signal, result, composition_units="weight"):
    """
    Pasa el resultado a s.quantification(method='CL') de eXSpy, rellenando
    Sample.elements / xray_lines desde el registro por elemento.
    """
    els = [e for e, r in result.items() if r["wt%"] is not None]
    signal.set_elements(els)
    signal.set_lines([f"{e}_{result[e]['line']}" for e in els])
    ints = []
    for e in els:
        I = hs.signals.BaseSignal(np.array(result[e]["area"]))
        I.metadata.Sample = {"xray_lines": [f"{e}_{result[e]['line']}"], "elements": [e]}
        ints.append(I)
    q = signal.quantification(ints, method="CL", factors=[result[e]["k"] for e in els],
                              composition_units=composition_units, plot_result=False)
    return {e: float(np.squeeze(q[i].data)) for i, e in enumerate(els)}


def format_quant_table(result):
    """Tabla de texto con la cuantificación (útil para un Text/Label de Tkinter)."""
    head = f"{'El':<4}{'Línea':<7}{'E (keV)':>9}{'Área':>12}{'k':>8}{'wt%':>9}{'at%':>9}"
    rows = [head, "-" * len(head)]
    for el, r in result.items():
        if r["wt%"] is None:
            rows.append(f"{el:<4}{(r['line'] or '-'):<7}{'-':>9}{'-':>12}{'-':>8}{'-':>9}{'-':>9}  {r['note']}")
        else:
            rows.append(f"{el:<4}{r['line']:<7}{r['energy_keV']:>9.3f}{r['area']:>12.0f}"
                        f"{r['k']:>8.3f}{r['wt%']:>9.2f}{r['at%']:>9.2f}")
    return "\n".join(rows)