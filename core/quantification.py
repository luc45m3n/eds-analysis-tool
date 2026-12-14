import logging
import re
from typing import List, Dict, Any, Optional
import numpy as np
import pandas as pd
import exspy
from exspy.misc.elements import elements_db

# Importar el nuevo módulo de deconvolución
from core.perform_deconvolution import perform_deconvolution

logger = logging.getLogger(__name__)


def _scalar(x) -> float:
    """Extrae un valor escalar float de un objeto HyperSpy o de un número."""
    return float(x.data[0]) if hasattr(x, 'data') else float(x)


def _build_result(
    valid: bool,
    total_counts: float,
    metadata: Dict[str, Any],
    signal=None,
    composition: Optional[pd.DataFrame] = None,
    eliminated: Optional[List[str]] = None,
    energy_dict: Optional[Dict[str, float]] = None,
    line_dict: Optional[Dict[str, str]] = None,
    error: Optional[str] = None,
    method: str = "default",
    model=None,
) -> Dict[str, Any]:
    return {
        'valid': valid,
        'composition': composition if composition is not None else pd.DataFrame(),
        'total_counts': total_counts,
        'eliminated_elements': eliminated if eliminated is not None else [],
        'energy_dict': energy_dict if energy_dict is not None else {},
        'line_dict': line_dict if line_dict is not None else {},
        'metadata': metadata,
        'signal': signal,
        'error': error,
        'method': method,
        'model': model,
    }


def _calculate_snr(energy, y_data, x_data, window_width=0.15):
    idx_peak = np.argmin(np.abs(x_data - energy))
    if idx_peak < 5 or idx_peak >= len(x_data) - 5:
        return 0.0
    half_width = max(1, int(window_width / 2 / (x_data[1] - x_data[0])))
    idx_start = max(0, idx_peak - half_width)
    idx_end = min(len(x_data) - 1, idx_peak + half_width)
    y_peak = y_data[idx_peak]
    y_background = np.median(y_data[idx_start:idx_end])
    signal_net = y_peak - y_background
    if signal_net <= 0:
        return 0.0
    noise_window = min(50, idx_peak // 2)
    idx_noise_start = max(0, idx_peak - noise_window - 30)
    idx_noise_end = max(1, idx_peak - noise_window)
    if idx_noise_end - idx_noise_start < 10:
        noise_std = np.std(y_data)
    else:
        noise_std = np.std(y_data[idx_noise_start:idx_noise_end])
    if noise_std == 0:
        return 0.0
    return signal_net / noise_std


def _lookup_line_energy(elem: str, line: str) -> Optional[float]:
    try:
        element_obj = getattr(exspy.material.elements, elem)
        return float(element_obj.Atomic_properties.Xray_lines[line].energy_keV)
    except Exception as e:
        logger.debug(f"Lookup por atributos falló para {elem}{line}: {e}")
    try:
        return float(elements_db[elem]['Atomic_properties']['Xray_lines'][line]['energy (keV)'])
    except Exception as e:
        logger.debug(f"Lookup por diccionario falló para {elem}_{line}: {e}")
    return None


def _get_energies_from_signal(signal, elements_list):
    energy_dict = {}
    try:
        intensities = signal.get_lines_intensity()
        for sig in intensities:
            title = sig.metadata.General.title if hasattr(sig.metadata, 'General') else ""
            m = re.search(r'(\w+)(\w+)\s+at\s+([\d.]+)\s*keV', title)
            if m:
                elemento = m.group(1)
                energy = float(m.group(3))
                energy_dict[elemento] = energy
    except Exception as e:
        logger.debug(f"No se pudieron obtener energías desde intensidades: {e}")
    for elem in elements_list:
        if elem in energy_dict:
            continue
        energy = _lookup_line_energy(elem, 'Ka')
        if energy is None:
            energy = _lookup_line_energy(elem, 'La')
        if energy is not None:
            energy_dict[elem] = energy
        else:
            logger.warning(f"No se encontró energía Ka ni La para el elemento '{elem}'")
    return energy_dict


def quantify_spectrum(
    signal,
    elements_data: List[Dict[str, Any]],
    min_total_counts: float = 100000.0,
    min_weight_percent: float = 1.0,
    snr_umbral: float = 3.0,
    method: str = 'CL',
    composition_units: str = 'weight',
    auto_refine: bool = True,
    metadata: Optional[Dict[str, Any]] = None,
    use_deconvolution: bool = False,
    integration_windows: Optional[List[float]] = None,
    background_windows: Optional[float] = None,
) -> Dict[str, Any]:
    
    if metadata is None:
        metadata = {}

    # Determinar el método de integración (fijo para toda la ejecución)
    if use_deconvolution:
        method_used = "deconvolution"
    elif integration_windows is not None:
        method_used = "custom_windows"
    else:
        method_used = "default"

    try:
        signal.set_signal_type("EDS_TEM")
    except Exception as e:
        logger.warning(f"No se pudo establecer tipo EDS_TEM: {e}")

    total_counts = float(signal.data.sum())
    if total_counts < min_total_counts:
        logger.info(f"Cuentas insuficientes: {total_counts:.0f} < {min_total_counts}")
        return _build_result(valid=False, total_counts=total_counts, metadata=metadata, signal=signal, method=method_used)

    kfactor_dict = {elem['elemento']: elem['kfactor'] for elem in elements_data}
    element_names = sorted(kfactor_dict.keys())
    percent_col = 'wt.%' if composition_units == 'weight' else 'at.%'

    x = signal.axes_manager[0].axis
    y = signal.data
    fallback_energy_dict = _get_energies_from_signal(signal, element_names)

    last_deconv_model = None
    def quantificar_con_elementos(elements_list):
        """Realiza la cuantificación para una lista de elementos (ordenada)."""
        nonlocal last_deconv_model
        signal.set_elements(elements_list)
        if 'Sample.xray_lines' in signal.metadata:
            del signal.metadata.Sample.xray_lines
        signal.add_lines()

        available_lines = signal.metadata.Sample.xray_lines
        filtered_lines = [l for l in available_lines if l.split('_')[0] in elements_list]

        if len(filtered_lines) != len(elements_list):
            line_elements = [l.split('_')[0] for l in filtered_lines]
            elements_to_use = [e for e in elements_list if e in line_elements]
            if not elements_to_use:
                raise ValueError("Ninguno de los elementos tiene líneas disponibles.")
            signal.set_elements(elements_to_use)
            signal.add_lines()
            filtered_lines = list(signal.metadata.Sample.xray_lines)
            elements_to_use = [l.split('_')[0] for l in filtered_lines]
        else:
            elements_to_use = elements_list

        local_energy_dict = {}
        local_line_dict = {}
        for line in filtered_lines:
            elem, line_type = line.split('_', 1)
            energy = _lookup_line_energy(elem, line_type)
            if energy is None:
                energy = fallback_energy_dict.get(elem)
            if energy is None:
                logger.warning(f"Failed to retrieve energy for {line}")
            local_energy_dict[elem] = energy
            local_line_dict[elem] = line_type

        # ==========================================================
        # LÓGICA DE INTEGRACIÓN / DECONVOLUCIÓN
        # ==========================================================
        if use_deconvolution:
            logger.info("Integration method: deconvolution (model-based)")
            
            deconv_result = perform_deconvolution(
                signal=signal,
                elements_list=elements_to_use,
                kfactor_dict=kfactor_dict,
                min_weight_percent=min_weight_percent,
                composition_units=composition_units,
            )
            
            if deconv_result.get('error'):
                raise ValueError(f"Deconvolution failed: {deconv_result['error']}")
            
            df_deconv = deconv_result['composition']
            active_elements = df_deconv['Element'].tolist()
            intensity_values = df_deconv['Intensity'].tolist()
            comp_values = df_deconv[percent_col].tolist()
            
            local_energy_dict = deconv_result['energy_dict']
            local_line_dict = deconv_result['line_dict']
            
            last_deconv_model = deconv_result.get('model')
            # Retornar EXACTAMENTE 5 valores
            return active_elements, intensity_values, comp_values, local_energy_dict, local_line_dict

        else:
            last_deconv_model = None
            # ==========================================================
            # MÉTODO TRADICIONAL (DEFAULT o CUSTOM WINDOWS)
            # ==========================================================
            integration_kwargs = {}
            
            if integration_windows is not None:
                # === CUSTOM WINDOWS ===
                ww_float = float(background_windows) if background_windows is not None else 1.0
                try:
                    # 1. Ventanas de fondo personalizadas
                    bw = signal.estimate_background_windows(
                        xray_lines=filtered_lines,
                        line_width=list(integration_windows),
                        windows_width=ww_float,
                    )
                    integration_kwargs['background_windows'] = bw
                    
                    # 2. Ventanas de integración personalizadas
                    iwindows = signal.estimate_integration_windows(
                        windows_width=float(integration_windows[0]),
                        xray_lines=filtered_lines
                    )
                    integration_kwargs['integration_windows'] = iwindows
                    
                    logger.info(f"Custom windows OK: integration={integration_windows}, background={ww_float}")
                except Exception as e:
                    logger.error(f"Error estimating custom windows: {e}")
                    integration_kwargs = {} # Fallback a default si falla
            else:
                # === DEFAULT ===
                logger.info("Integration method: default")

            intensities = signal.get_lines_intensity(**integration_kwargs)
            intensity_values = [_scalar(i) for i in intensities]

            if len(intensity_values) != len(elements_to_use):
                logger.error(
                    f"Mismatch: current xray_lines={list(signal.metadata.Sample.xray_lines)}, "
                    f"expected elements={elements_to_use}"
                )
                raise ValueError(
                    f"Number of intensities ({len(intensity_values)}) does not match elements ({len(elements_to_use)})"
                )

            factors = [kfactor_dict[e] for e in elements_to_use]
            composition = signal.quantification(
                intensities, method=method, factors=factors, composition_units=composition_units
            )
            comp_values = [_scalar(c) for c in composition]

            # Retornar EXACTAMENTE 5 valores
            return elements_to_use, intensity_values, comp_values, local_energy_dict, local_line_dict

    def recompute(elements_list) -> tuple:
        elems, intens, comps, energy_dict, line_dict = quantificar_con_elementos(sorted(elements_list))
        out = pd.DataFrame({'Element': elems, percent_col: comps, 'Intensity': intens})
        out.loc[out['Intensity'] < 0, percent_col] = 0.0
        return out, energy_dict, line_dict

    try:
        df, energy_dict, line_dict = recompute(element_names)
    except Exception as e:
        logger.error(f"Error in initial quantification: {e}")
        return _build_result(valid=False, total_counts=total_counts, metadata=metadata, signal=signal, error=str(e), method=method_used)

    eliminated: List[str] = []
    if auto_refine:
        max_iter = 20
        for _ in range(max_iter):
            if len(df) <= 1:
                if len(df) == 1:
                    df.loc[df.index[0], percent_col] = 100.0
                break

            snr_values = {}
            for elem in df['Element'].tolist():
                if elem in energy_dict and energy_dict[elem] is not None:
                    snr = _calculate_snr(energy_dict[elem], y, x)
                else:
                    max_intensity = df['Intensity'].max() if not df.empty else 1
                    intensity_ratio = df[df['Element'] == elem]['Intensity'].values[0] / max_intensity
                    snr = 5.0 if intensity_ratio >= 0.01 else 1.0
                snr_values[elem] = snr

            df['SNR'] = df['Element'].map(snr_values)
            below_threshold = df[
                (df[percent_col] < min_weight_percent) | (df['SNR'] < snr_umbral)
            ]

            if len(below_threshold) == 0:
                break

            min_idx = below_threshold[percent_col].idxmin()
            eliminated.append(df.loc[min_idx, 'Element'])
            remaining = df.drop(min_idx)['Element'].tolist()

            if len(remaining) <= 1:
                df = df.drop(min_idx).reset_index(drop=True)
                break

            try:
                df, energy_dict, line_dict = recompute(remaining)
            except Exception as e:
                logger.error(f"Error in refinement: {e}")
                break
        else:
            logger.warning(f"Refinement reached maximum iterations ({max_iter})")

    if 'SNR' in df.columns:
        df = df.drop(columns=['SNR'])

    return _build_result(
        valid=True,
        total_counts=total_counts,
        metadata=metadata,
        signal=signal,
        composition=df,
        eliminated=eliminated,
        energy_dict=energy_dict,
        line_dict=line_dict,
        method=method_used,
        model=last_deconv_model,
    )