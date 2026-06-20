"""
au_translation.py — Translate OpenFace 2.2 AU naming to the API contract.

OpenFace 2.2 emits keys like 'AU01', 'AU04', 'AU45'.
The frontend (and OF3 contract) expects 'au1', 'au4', 'au43'.

Specifically:
  - 'AU01' → 'au1'  (strip leading zero, lowercase prefix)
  - 'AU45' → 'au43' (Blink as proxy for Eyes Closed; PSPI literature convention)
"""
from __future__ import annotations

from typing import Optional


# Explicit map — covers all 17 OF2 intensity AUs.
# AU45 (Blink) is mapped to au43 (Eyes Closed) per PSPI literature.
_OF2_TO_CONTRACT = {
    "AU01": "au1",  "AU02": "au2",  "AU04": "au4",  "AU05": "au5",
    "AU06": "au6",  "AU07": "au7",  "AU09": "au9",  "AU10": "au10",
    "AU12": "au12", "AU14": "au14", "AU15": "au15", "AU17": "au17",
    "AU20": "au20", "AU23": "au23", "AU25": "au25", "AU26": "au26",
    "AU45": "au43",
    # AU28 is presence-only in OF2.2; not in intensity output.
    "AU28": "au28",
}

CONTRACT_AU_KEYS = list(set(_OF2_TO_CONTRACT.values()))


def translate_intensity(of2_au: dict[str, float]) -> dict[str, Optional[float]]:
    """Convert OF2 intensity dict {AU01: 0.43, ...} → contract {au1: 0.43, ...}.

    Returned dict is keyed by every contract AU label; missing values become None
    so the frontend can distinguish 'AU not predicted' from 'AU = 0.0'.
    """
    out: dict[str, Optional[float]] = {label: None for label in _OF2_TO_CONTRACT.values()}
    for of2_key, value in of2_au.items():
        contract_key = _OF2_TO_CONTRACT.get(of2_key)
        if contract_key:
            out[contract_key] = float(value)
    return out


def translate_presence(of2_au: dict[str, int]) -> dict[str, int]:
    """Convert OF2 presence dict {AU01: 0, AU05: 1, ...} → {au1: 0, au5: 1, ...}.

    Unmatched OF2 keys are silently dropped.
    """
    out: dict[str, int] = {}
    for of2_key, value in of2_au.items():
        contract_key = _OF2_TO_CONTRACT.get(of2_key)
        if contract_key:
            out[contract_key] = int(value)
    return out
