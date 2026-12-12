"""
Event library: real moments where big positioning may have shown up before the news.

Each event is a test point now and a training label later. For every event that falls inside the data,
the scorecard checks ALL markets over the trading days before it:
  - which chunks started or grew, in which direction, and how many days before
  - whether the market was in storm mode, and whether anything built against the crowd
  - what each market's futures did right after (1 and 5 trading days)

"expect" says which way the news pushed each market (+1 up, -1 down), so a chunk that pointed the right way
before the news counts as a hit. Add events here as they happen; nothing else needs to change.
"""
from __future__ import annotations

EVENTS = [
    {
        "id": "oil-whale-mar23", "date": "2026-03-23", "kind": "macro",
        "title": "Oil whale sale before Trump's 'productive talks' post",
        "what": "About $500M of oil futures sold ~15 minutes before Trump said he'd delay strikes on Iran's energy "
                "infrastructure; crude fell sharply. Unusual S&P futures buying in the same minutes.",
        "expect": {"CL": -1, "ES": +1, "NQ": +1},
        "source": "Reuters / FT via Kitco, Mar 24 2026",
    },
    {
        "id": "oil-whale-apr07", "date": "2026-04-07", "kind": "macro",
        "title": "$950M oil sale hours before the Iran ceasefire",
        "what": "About 8,600 lots of Brent and WTI sold at 19:45 GMT; Trump announced a two-week ceasefire around "
                "22:30 GMT and crude fell ~15%.",
        "expect": {"CL": -1, "ES": +1, "NQ": +1},
        "source": "Reuters via Barchart, Apr 8 2026",
    },
    {
        "id": "oil-whale-apr21", "date": "2026-04-21", "kind": "macro",
        "title": "$430M oil sale before the ceasefire extension",
        "what": "Fourth well-timed oil sale, ~15 minutes before Trump extended the ceasefire.",
        "expect": {"CL": -1},
        "source": "Reuters via Yahoo Finance, Apr 22 2026",
    },
    {
        "id": "selloff-oct30", "date": "2026-10-30", "kind": "macro",
        "title": "Friday stock sell-off, then oil drops on Iran diplomacy",
        "what": "Worst stock day since June on Friday Oct 30 (Nvidia -4.2%); on Monday Nov 2 Brent fell 7.6% on "
                "hopes for US-Iran diplomacy.",
        "expect": {"ES": -1, "NQ": -1, "CL": -1},
        "source": "AP via AJC, Nov 2 2026",
    },
    {
        "id": "nvda-scandal", "date": "2026-11-06", "kind": "company",
        "title": "Nvidia: Jensen Huang scandal breaks",
        "what": "Reports about Huang's conduct; NVDA fell as much as 19% over the following week.",
        "expect": {"NQ": -1, "ES": -1, "NVDA": -1},
        "source": "TechCrunch, Nov 12 2026",
    },
    {
        "id": "nvda-resign", "date": "2026-11-12", "kind": "company",
        "title": "Nvidia: Huang resigns, CFO Kress interim CEO",
        "what": "Board accepts resignation; NVDA down ~12% the next morning.",
        "expect": {"NQ": -1, "ES": -1, "NVDA": -1},
        "source": "NVIDIA press release; TechCrunch, Nov 12 2026",
    },
    {
        "id": "nvda-return", "date": "2026-11-23", "kind": "company",
        "title": "Nvidia: Huang reinstated as CEO",
        "what": "Board reinstates Huang eleven days after he resigned; the market rallied.",
        "expect": {"NQ": +1, "ES": +1, "NVDA": +1},
        "source": "Neoteo / NVIDIA, Nov 23 2026",
    },
]

LOOKBACK = 10      # trading days before the event that count as "before"
