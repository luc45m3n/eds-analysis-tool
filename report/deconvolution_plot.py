# -*- coding: utf-8 -*-
"""
Generación de gráficos diagnósticos para deconvolución de espectros EDS.
Thread-safe: usa Figure + backend Agg, sin tocar el estado global de pyplot.
"""

import threading
import numpy as np
from pathlib import Path
from matplotlib import colormaps
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg

# Serializa solo el renderizado/guardado (el layout de texto de matplotlib
# no es del todo seguro entre hilos).
_plot_lock = threading.Lock()


def generate_deconvolution_plot(
    signal,
    model,
    composition_df,
    line_dict: dict,
    output_path: Path,
    metadata: dict
):
    """
    Genera y guarda un gráfico de alta resolución con el ajuste gaussiano,
    espectro experimental y cuadro de texto cuantitativo.
    """
    eje_energia = signal.axes_manager.signal_axes[0].axis
    intensidad_experimental = signal.data
    dispersion = eje_energia[1] - eje_energia[0]

    # Figura independiente de pyplot (segura en hilos y sin GUI)
    fig = Figure(figsize=(10, 6))
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    ax.plot(eje_energia, intensidad_experimental, color='black', alpha=0.4,
            label='Experimental Spectra')

    colores_base = ['blue', 'forestgreen', 'purple', 'darkorange', 'crimson', 'teal', 'gold']
    active_elements = composition_df['Element'].tolist()

    if len(active_elements) <= len(colores_base):
        paleta = colores_base
    else:
        cmap = colormaps['tab20']          # 20 colores distinguibles
        paleta = [cmap(i % 20) for i in range(len(active_elements))]

    colores = {el: paleta[i] for i, el in enumerate(active_elements)}

    # Color por ELEMENTO (cubre Ka, Kb, La, Lb... del mismo elemento)
    active_elements = composition_df['Element'].tolist()
    colores = {el: colores_base[i % len(colores_base)]
               for i, el in enumerate(active_elements)}

    energies_present = []
    for el in active_elements:
        linea = line_dict.get(el)
        nombre_objetivo = f"{el}_{linea}" if linea else None

        # Componentes gaussianos del elemento con área positiva
        candidatos = [
            c for c in model
            if hasattr(c, 'A') and hasattr(c, 'centre') and hasattr(c, 'sigma')
            and c.name.split('_')[0] == el and float(c.A.value) > 0
        ]

        # Solo la línea usada en la cuantificación (la de la anotación)
        comp = next((c for c in candidatos if c.name == nombre_objetivo), None)
        if comp is None and candidatos:
            # Respaldo: la línea con mayor área
            comp = max(candidatos, key=lambda c: float(c.A.value))
        if comp is None:
            continue

        area = float(comp.A.value)
        centre = float(comp.centre.value)
        sigma = float(comp.sigma.value)
        energies_present.append(centre)

        y_gauss = (area / (sigma * np.sqrt(2 * np.pi))) \
            * np.exp(-((eje_energia - centre) ** 2) / (2 * sigma ** 2)) * dispersion
        etiqueta_linea = comp.name.split('_', 1)[1]
        ax.plot(eje_energia, y_gauss, color=colores[el], linewidth=2.5,
                label=f'{el} {etiqueta_linea}')

    # Zoom dinámico según las energías presentes
    if energies_present:
        min_e = max(0.0, min(energies_present) - 0.8)
        max_e = max(energies_present) + 0.8
        ax.set_xlim(min_e, max_e)

        indices_zoom = np.where((eje_energia >= min_e) & (eje_energia <= max_e))
        if len(indices_zoom[0]) > 0:
            max_y_zoom = np.max(intensidad_experimental[indices_zoom])
            ax.set_ylim(-10, max_y_zoom * 1.15)

    # Cuadro de texto cuantitativo
    percent_col = [c for c in composition_df.columns if '%' in c][0]
    texto_cuant = "Cuantificación (Deconvolution):\n" + "-" * 35 + "\n"
    for _, row in composition_df.iterrows():
        el = row['Element']
        val = row[percent_col]
        intensity = row['Intensity']
        line = line_dict.get(el, 'Ka')
        texto_cuant += f"{el} ({line}): Intensity = {intensity:.1f} → {val:.1f} {percent_col}\n"

    props = dict(boxstyle='round', facecolor='white', alpha=0.8, edgecolor='gray')
    ax.text(0.03, 0.95, texto_cuant.strip(), transform=ax.transAxes, fontsize=9.5,
            verticalalignment='top', bbox=props)

    area_str = metadata.get("Area", "Sample")
    spot_str = metadata.get("Spot", "")
    ax.set_xlabel("Energy (keV)", fontsize=12)
    ax.set_ylabel("Intensity (Counts)", fontsize=12)
    ax.set_title(f"Deconvolution Analysis: {area_str} - {spot_str}", fontsize=14)
    n_entradas = len(ax.get_legend_handles_labels()[0])
    ax.legend(loc='upper right', fontsize=9, ncol=1 if n_entradas <= 8 else 2)
    ax.grid(True, linestyle=':', alpha=0.6)

    with _plot_lock:
        fig.tight_layout()
        fig.savefig(output_path, dpi=300)