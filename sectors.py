"""Sector mapping + SPDR sector-ETF universe used for the relative-strength gate.

The scanner computes 20-day returns for each of the 11 SPDR Select Sector
ETFs, ranks them, and routes single-stock candidates toward sectors that
are already moving in the trade's direction (CALL candidates favor
top-ranked sectors, PUT candidates favor bottom-ranked sectors).

The ``SYMBOL_TO_SECTOR`` map covers the universe shipped in ``symbols.txt``.
Unmapped symbols silently fall back to ``None`` / neutral scoring.
"""
from __future__ import annotations

from typing import Dict, List

# 11 SPDR Select Sector ETFs — this is IBKR-tradable, has clean liquid
# price history, and maps 1:1 to GICS sectors, which makes sector
# attribution unambiguous vs. using e.g. XBI (industry) or QQQ (factor).
SECTOR_ETFS: List[str] = [
    "XLK",   # Technology
    "XLV",   # Health Care
    "XLF",   # Financials
    "XLY",   # Consumer Discretionary
    "XLP",   # Consumer Staples
    "XLI",   # Industrials
    "XLE",   # Energy
    "XLU",   # Utilities
    "XLRE",  # Real Estate
    "XLB",   # Materials
    "XLC",   # Communication Services
]

SECTOR_NAME: Dict[str, str] = {
    "XLK": "Technology",
    "XLV": "Health Care",
    "XLF": "Financials",
    "XLY": "Consumer Discretionary",
    "XLP": "Consumer Staples",
    "XLI": "Industrials",
    "XLE": "Energy",
    "XLU": "Utilities",
    "XLRE": "Real Estate",
    "XLB": "Materials",
    "XLC": "Communication Services",
}

# Single-stock -> SPDR sector ETF. Covers the liquid-mega-cap set.
# We intentionally skip ETFs (they are their own asset class) — callers
# should check `is_etf` before mapping.
SYMBOL_TO_SECTOR: Dict[str, str] = {
    # Technology
    "AAPL": "XLK", "MSFT": "XLK", "NVDA": "XLK", "AMD": "XLK", "AVGO": "XLK",
    "ORCL": "XLK", "CRM": "XLK", "ADBE": "XLK", "INTC": "XLK", "QCOM": "XLK",
    "TXN": "XLK", "CSCO": "XLK", "IBM": "XLK", "NOW": "XLK", "PANW": "XLK",
    "ANET": "XLK", "MU": "XLK", "AMAT": "XLK", "LRCX": "XLK", "KLAC": "XLK",
    "SNPS": "XLK", "CDNS": "XLK", "FTNT": "XLK", "CRWD": "XLK", "MDB": "XLK",
    "DDOG": "XLK", "SNOW": "XLK", "NET": "XLK", "PLTR": "XLK", "SMCI": "XLK",
    "ARM": "XLK", "ZM": "XLK", "DOCN": "XLK", "WDAY": "XLK", "TEAM": "XLK",
    "INTU": "XLK", "ADSK": "XLK",

    # Communication Services
    "GOOGL": "XLC", "GOOG": "XLC", "META": "XLC", "NFLX": "XLC", "DIS": "XLC",
    "TMUS": "XLC", "CMCSA": "XLC", "VZ": "XLC", "T": "XLC", "SPOT": "XLC",
    "PINS": "XLC", "SNAP": "XLC", "RBLX": "XLC", "EA": "XLC", "TTWO": "XLC",
    "ROKU": "XLC", "PARA": "XLC", "WBD": "XLC",
    # S&P 100 additions.
    "CHTR": "XLC",

    # Consumer Discretionary
    "AMZN": "XLY", "TSLA": "XLY", "HD": "XLY", "NKE": "XLY", "SBUX": "XLY",
    "MCD": "XLY", "LOW": "XLY", "TJX": "XLY", "BKNG": "XLY", "MAR": "XLY",
    "CMG": "XLY", "F": "XLY", "GM": "XLY", "ABNB": "XLY", "LVS": "XLY",
    "MGM": "XLY", "DKNG": "XLY", "DASH": "XLY", "UBER": "XLY", "LYFT": "XLY",
    "RIVN": "XLY", "LCID": "XLY", "ETSY": "XLY", "EBAY": "XLY", "RL": "XLY",
    "LULU": "XLY", "DECK": "XLY",

    # Consumer Staples
    "WMT": "XLP", "PG": "XLP", "KO": "XLP", "PEP": "XLP", "COST": "XLP",
    "PM": "XLP", "MO": "XLP", "MDLZ": "XLP", "CL": "XLP", "KMB": "XLP",
    "GIS": "XLP", "KHC": "XLP", "STZ": "XLP", "HSY": "XLP", "K": "XLP",
    "KR": "XLP", "TGT": "XLP",

    # Financials
    "JPM": "XLF", "BAC": "XLF", "WFC": "XLF", "MS": "XLF", "GS": "XLF",
    "C": "XLF", "BLK": "XLF", "SCHW": "XLF", "AXP": "XLF", "V": "XLF",
    "MA": "XLF", "PYPL": "XLF", "SQ": "XLF", "COF": "XLF", "USB": "XLF",
    "PNC": "XLF", "TFC": "XLF", "ICE": "XLF", "CME": "XLF", "SPGI": "XLF",
    "MCO": "XLF", "AON": "XLF", "MMC": "XLF", "BRK.B": "XLF", "COIN": "XLF",
    "HOOD": "XLF", "SOFI": "XLF",
    # S&P 100 additions (mapped to XLF per SPDR Select sector membership).
    "AIG": "XLF", "BK": "XLF", "MET": "XLF", "BRK B": "XLF",

    # Health Care
    "UNH": "XLV", "JNJ": "XLV", "LLY": "XLV", "PFE": "XLV", "ABBV": "XLV",
    "MRK": "XLV", "TMO": "XLV", "ABT": "XLV", "DHR": "XLV", "ISRG": "XLV",
    "MDT": "XLV", "BMY": "XLV", "AMGN": "XLV", "GILD": "XLV", "CVS": "XLV",
    "HUM": "XLV", "ELV": "XLV", "CI": "XLV", "VRTX": "XLV", "REGN": "XLV",
    "MRNA": "XLV", "BIIB": "XLV", "BNTX": "XLV", "NVO": "XLV", "ZTS": "XLV",
    "SYK": "XLV", "BSX": "XLV", "EW": "XLV",

    # Industrials
    "BA": "XLI", "CAT": "XLI", "DE": "XLI", "GE": "XLI", "HON": "XLI",
    "UPS": "XLI", "FDX": "XLI", "LMT": "XLI", "RTX": "XLI", "NOC": "XLI",
    "GD": "XLI", "UNP": "XLI", "CSX": "XLI", "NSC": "XLI", "MMM": "XLI",
    "EMR": "XLI", "ETN": "XLI", "ITW": "XLI", "PH": "XLI", "WM": "XLI",

    # Energy
    "XOM": "XLE", "CVX": "XLE", "COP": "XLE", "SLB": "XLE", "EOG": "XLE",
    "PSX": "XLE", "MPC": "XLE", "VLO": "XLE", "OXY": "XLE", "PXD": "XLE",
    "HAL": "XLE", "BKR": "XLE", "DVN": "XLE", "FANG": "XLE",

    # Utilities
    "NEE": "XLU", "DUK": "XLU", "SO": "XLU", "D": "XLU", "AEP": "XLU",
    "EXC": "XLU", "XEL": "XLU", "SRE": "XLU", "PCG": "XLU", "ED": "XLU",

    # Real Estate
    "PLD": "XLRE", "AMT": "XLRE", "EQIX": "XLRE", "CCI": "XLRE", "SPG": "XLRE",
    "O": "XLRE", "PSA": "XLRE", "DLR": "XLRE", "WELL": "XLRE", "VICI": "XLRE",

    # Materials
    "LIN": "XLB", "SHW": "XLB", "APD": "XLB", "FCX": "XLB", "ECL": "XLB",
    "NEM": "XLB", "DOW": "XLB", "NUE": "XLB", "CF": "XLB", "MOS": "XLB",
}


def sector_for(symbol: str) -> str | None:
    """Return the SPDR sector ETF ticker for a single stock, or None."""
    return SYMBOL_TO_SECTOR.get(symbol.upper())
