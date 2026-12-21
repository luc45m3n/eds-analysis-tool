# -*- coding: utf-8 -*-
"""
Deconvolution based on HyperSpy's automatic model for EDS quantification.

Workflow:

    1 - Create an automatic model of the spectrum (HyperSpy detects peaks).

    2 -  Fit the background and initial model.

    3 - Iterative loop: calculate atomic/weight percentages, remove the element 
    with the lowest contribution if it falls below the threshold, remove its 
    components from the model, refit, and repeat until convergence.

This approach takes advantage of the fact that HyperSpy already knows the 
theoretical profiles of X-ray emission lines (Kα, Kβ, Lα, etc.) and their 
relative intensities, ensuring that overlapping peak separation is physically consistent.
"""

import logging
import numpy as np
import pandas as pd
import hyperspy.api as hs
import exspy

logger = logging.getLogger(__name__)


def _get_atomic_weight(element: str) -> float:
    """Retrieves the atomic weight from the eXSpy database."""
    try:
        elem_obj = getattr(exspy.material.elements, element)
        return float(elem_obj.General_properties.atomic_weight)
    except Exception as e:
        logger.warning(f"Could not retrieve the atomic weight for {element}: {e}")
        return 1.0


def _get_line_energy(element: str, line: str = 'Ka') -> float | None:
    """Retrieves the energy (keV) of an X-ray line."""
    try:
        elem_obj = getattr(exspy.material.elements, element)
        return float(getattr(elem_obj.Atomic_properties.Xray_lines, line).energy_keV)
    except Exception:
        return None

def _extract_filtered_areas(model) -> dict:
    """
    Extracts the peak areas, ensuring that the correct X-ray line family is used for 
    each element (e.g., _La for rare earth elements, _Ka for transition metals and light 
    elements).
    """
    elementos_familia_l = {'La', 'Ce', 'Pr', 'Nd', 'Sm', 'Eu', 'Gd', 'Tb', 'Dy', 'Ho', 'Er', 'Tm', 'Yb', 'Lu'}
    
    raw = {}
    for comp in model:
        name = comp.name  # Ej: 'Ce_La', 'Ce_Ka', 'Al_Ka'
        if hasattr(comp, 'A'):
            element = name.split('_')[0]
            familia = name.split('_')[1] # 'Ka', 'La', etc.
            area = float(comp.A.value)
            
            if area > 0:
                # Regla estricta por física de rayos X en TEM
                if element in elementos_familia_l:
                    # Para tierras raras, solo nos interesa la familia L (preferentemente _La)
                    if familia.startswith('L'):
                        raw.setdefault(element, []).append((name, area))
                else:
                    # Para elementos ligeros/transición, nos interesa la familia K
                    if familia.startswith('K'):
                        raw.setdefault(element, []).append((name, area))

    result = {}
    for element, lines in raw.items():
        if lines:
            # Seleccionar la línea óptima dentro de la familia permitida
            best_name, best_area = max(lines, key=lambda x: x[1])
            result[element] = {'componente': best_name, 'A_value': best_area}
            
    return result


def perform_deconvolution(
    signal,
    elements_list: list[str],
    kfactor_dict: dict[str, float],
    beam_energy: float | None = None,
    min_weight_percent: float = 1.0,
    composition_units: str = 'weight',
    max_iterations: int = 20,
) -> dict:
    """
    Performs EDS quantification using model-based deconvolution with iterative 
    refinement based on a percentage threshold.

    Returns
    -------
    dict con claves:
        - composition: pd.DataFrame with Element, wt.%/at.%, Intensity
        - eliminated_elements: list
        - energy_dict: dict
        - line_dict: dict
        - intensity_dict: dict (Net area per element)
    """
    # 1. Obtener beam_energy del metadata si no se pasó
    if beam_energy is None:
        try:
            beam_energy = float(signal.metadata.Acquisition_instrument.TEM.beam_energy)
        except Exception:
            beam_energy = 200.0
            logger.warning(f"beam_energy unavailable; using default {beam_energy} keV")

    # 2. Crear modelo automático de HyperSpy
    model = signal.create_model()

    # 3. Ajustar fondo y modelo inicial
    try:
        model.fit_background()
        model.fit()
    except Exception as e:
        logger.error(f"Error during initial model fitting: {e}")
        return {
            'composition': pd.DataFrame(),
            'eliminated_elements': list(elements_list),
            'energy_dict': {},
            'line_dict': {},
            'intensity_dict': {},
            'error': f'Initial fit failed: {e}'
        }

    # 4. Filtrar componentes: solo mantener los elementos de interest_list
    #    (HyperSpy puede haber detectado contaminantes como C, O, Cu, etc.)
    elementos_set = set(elements_list)
    for comp in tuple(model):
        name = comp.name
        if hasattr(comp, 'A'):
            element = name.split('_')[0]
            if element not in elementos_set:
                logger.debug(f"Removing unwanted component: {name}")
                model.remove(comp)

    # Re-ajustar tras remover contaminantes
    try:
        model.fit()
    except Exception as e:
        logger.warning(f"Error during refitting after contaminant filtering: {e}")

    # 5. Extraer áreas iniciales
    max_areas = _extract_filtered_areas(model)

    if not max_areas:
        return {
            'composition': pd.DataFrame(),
            'eliminated_elements': list(elements_list),
            'energy_dict': {},
            'line_dict': {},
            'intensity_dict': {},
            'error': 'No valid components in model'
        }

    # 6. Bucle iterativo de refinamiento por umbral
    eliminated = []
    active_elements = set(max_areas.keys())

    for iteration in range(max_iterations):
        # Calcular porcentajes según unidades
        parciales = {}
        suma_total = 0.0

        for element, data in max_areas.items():
            intensity = data['A_value']
            k = kfactor_dict.get(element, 1.0)

            if composition_units == 'atomic':
                aw = _get_atomic_weight(element)
                valor = (intensity * k) / aw
            else:
                valor = intensity * k

            parciales[element] = valor
            suma_total += valor

        if suma_total == 0:
            break

        porcentajes = {e: (v / suma_total) * 100 for e, v in parciales.items()}

        # Buscar el elemento con menor porcentaje por debajo del umbral
        elemento_a_eliminar = None
        menor_pct = 100.0
        for element, pct in porcentajes.items():
            if pct < min_weight_percent and pct < menor_pct:
                menor_pct = pct
                elemento_a_eliminar = element

        # Criterio de parada: todos los elementos superan el umbral
        if elemento_a_eliminar is None:
            logger.info(f"Convergence achieved at iteration {iteration + 1}")
            break

        # Eliminar elemento
        logger.info(
            f"Iteration {iteration + 1}: '{elemento_a_eliminar}' "
            f"({menor_pct:.2f}%) Below the threshold. Removing..."
        )
        eliminated.append(elemento_a_eliminar)
        active_elements.discard(elemento_a_eliminar)
        del max_areas[elemento_a_eliminar]

        # Remover componentes del modelo
        for comp in tuple(model):
            if comp.name.split('_')[0] == elemento_a_eliminar:
                model.remove(comp)

        # Re-ajustar modelo
        try:
            model.fit()
        except Exception as e:
            logger.warning(f"Error during refitting at iteration {iteration + 1}: {e}")
            break

        # Actualizar áreas máximas tras re-ajuste
        max_areas = _extract_filtered_areas(model)
        # Si no quedan elementos, salir
        if not max_areas:
            break

    # 7. Calcular composición final
    if not max_areas:
        return {
            'composition': pd.DataFrame(),
            'eliminated_elements': eliminated,
            'energy_dict': {},
            'line_dict': {},
            'intensity_dict': {},
            'error': 'All elements eliminated during refinement'
        }

    parciales = {}
    suma_total = 0.0
    intensity_dict = {}

    for element, data in max_areas.items():
        intensity = data['A_value']
        intensity_dict[element] = intensity
        k = kfactor_dict.get(element, 1.0)

        if composition_units == 'atomic':
            aw = _get_atomic_weight(element)
            valor = (intensity * k) / aw
        else:
            valor = intensity * k

        parciales[element] = valor
        suma_total += valor

    percent_col = 'at.%' if composition_units == 'atomic' else 'wt.%'
    porcentajes_finales = {e: (v / suma_total) * 100 for e, v in parciales.items()}

    # Construir diccionarios de energía y línea
    energy_dict = {}
    line_dict = {}
    for element in porcentajes_finales.keys():
        line = max_areas[element]['componente'].split('_', 1)[1]   # 'Ka', 'La', ...
        line_dict[element] = line
        energy = _get_line_energy(element, line)
        if energy is not None:
            energy_dict[element] = energy

    # DataFrame de composición
    df = pd.DataFrame({
        'Element': list(porcentajes_finales.keys()),
        percent_col: list(porcentajes_finales.values()),
        'Intensity': [intensity_dict[e] for e in porcentajes_finales.keys()]
    })

    return {
        'composition': df,
        'eliminated_elements': eliminated,
        'energy_dict': energy_dict,
        'line_dict': line_dict,
        'intensity_dict': intensity_dict,
        'active_elements': list(porcentajes_finales.keys()),
        'model': model,
        'error': None
    }