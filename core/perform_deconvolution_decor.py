# -*- coding: utf-8 -*-
"""
Wrapper (adaptador) para conectar la GUI con el motor de deconvolución avanzado (eds_cliff_lorimer).
"""
import logging
from typing import Dict, List, Optional
import pandas as pd
import numpy as np

# Importamos el motor avanzado
from core.eds_cliff_lorimer import perform_eds_deconvolution

logger = logging.getLogger(__name__)

def perform_deconvolution(
    signal,
    elements_list: List[str],
    kfactor_dict: Dict[str, float],
    beam_energy: Optional[float] = None,
    min_weight_percent: float = 1.0,
    composition_units: str = "weight",
    max_iterations: int = 20,  # No usado en el motor avanzado, pero mantenido por compatibilidad de firma
) -> Dict:
    """
    Adapta la salida de perform_eds_deconvolution al formato que espera quantification.py.
    """
    # 1. Obtener beam_energy si no viene
    if beam_energy is None:
        try:
            beam_energy = float(signal.metadata.Acquisition_instrument.TEM.beam_energy)
        except Exception:
            beam_energy = 200.0

    # 2. Convertir kfactor_dict {'Fe': 1.52} -> {'Fe_Ka': 1.52} (el motor requiere especificar la línea)
    kfactors_new = {f"{elem}_Ka": k for elem, k in kfactor_dict.items()}

    # 3. Llamar al motor avanzado
    try:
        result = perform_eds_deconvolution(
            signal=signal,
            elements_list=elements_list,
            beam_energy=beam_energy,
            kfactors=kfactors_new,
            plot=False,
        )
    except Exception as e:
        logger.error(f"Error en perform_eds_deconvolution: {e}")
        return {
            'composition': pd.DataFrame(),
            'eliminated_elements': list(elements_list),
            'energy_dict': {},
            'line_dict': {},
            'intensity_dict': {},
            'active_elements': [],
            'error': str(e)
        }

    # 4. Formatear la salida para que coincida con lo que espera quantification.py
    composition_rows = []
    energy_dict = {}
    line_dict = {}
    intensity_dict = {}
    active_elements = []

    percent_col = "at.%" if composition_units == "atomic" else "wt.%"

    for elem, data in result.items():
        if data.get("wt%") is None:
            continue # Elemento no cuantificado
        
        composition_rows.append({
            "Element": elem,
            percent_col: data["wt%"] if composition_units == "weight" else data["at%"],
            "Intensity": data["area"]  # ¡OJO! Aquí usamos 'Intensity' en inglés
        })
        energy_dict[elem] = data["energy_keV"]
        line_dict[elem] = data["line"]
        intensity_dict[elem] = data["area"]
        active_elements.append(elem)

    df = pd.DataFrame(composition_rows)

    return {
        'composition': df,
        'eliminated_elements': [], # El refinamiento lo hace quantification.py
        'energy_dict': energy_dict,
        'line_dict': line_dict,
        'intensity_dict': intensity_dict,
        'active_elements': active_elements,
        'error': None
    }