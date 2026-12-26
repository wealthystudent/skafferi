# SPDX-License-Identifier: Apache-2.0

"""Generate the packaged synthetic 40-order fixture dataset (``synthetic_40.json``).

Every value is invented here from a fixed seed: product names come from a generic
Norwegian grocery vocabulary, refs are sequential synthetic ids, recipe titles are
combinatorial and recipe creators are placeholder labels. Nothing is derived from
any real household, store or person.

Usage::

    uv run python tools/gen_synthetic_fixture.py            # rewrite the packaged file
    uv run python tools/gen_synthetic_fixture.py --check    # fail if the file is stale
    uv run python tools/gen_synthetic_fixture.py --stats    # print summary statistics
"""

import argparse
import itertools
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from random import Random
from statistics import median
from typing import Any, Final

SEED: Final[int] = 40_2026_12
N_ORDERS: Final[int] = 40
FIRST_ORDER_ON: Final[date] = date(2024, 1, 5)
CURRENCY: Final[str] = "NOK"
DEFAULT_OUT: Final[Path] = Path(
    "packages/skafferi-fixture/src/skafferi_fixture/data/synthetic_40.json"
)

# Placeholder recipe creators. None of these are real people or publishers.
RECIPE_CREATORS: Final[tuple[str | None, ...]] = (
    "Testkjøkken A",
    "Testkjøkken A",
    "Testkjøkken A",
    "Testkjøkken B",
    "Testkjøkken B",
    "Testkjøkken C",
    "Eksempelkokk 1",
    "Eksempelkokk 2",
    None,
)

# (category, base name, ((size label, price øre), ...), organic variant allowed)
_CatalogueRow = tuple[str, str, tuple[tuple[str, int], ...], bool]

_CATALOGUE: Final[tuple[_CatalogueRow, ...]] = (
    # Meieri, ost og egg
    ("Meieri, ost og egg", "Helmelk", (("1 l", 2390), ("1,75 l", 3690)), True),
    ("Meieri, ost og egg", "Lettmelk", (("1 l", 2290), ("1,75 l", 3490)), True),
    ("Meieri, ost og egg", "Skummet melk", (("1 l", 2190),), False),
    ("Meieri, ost og egg", "Kulturmelk", (("1 l", 2590),), False),
    ("Meieri, ost og egg", "Kakaomelk", (("0,5 l", 2490), ("1 l", 3590)), False),
    ("Meieri, ost og egg", "Laktosefri lettmelk", (("1 l", 2790),), False),
    ("Meieri, ost og egg", "Matfløte", (("0,3 l", 2190), ("0,5 l", 3190)), False),
    ("Meieri, ost og egg", "Kremfløte", (("0,3 l", 2690), ("0,5 l", 3790)), True),
    ("Meieri, ost og egg", "Rømme", (("0,3 l", 2190),), True),
    ("Meieri, ost og egg", "Lettrømme", (("0,3 l", 2090),), False),
    ("Meieri, ost og egg", "Crème fraîche", (("0,3 l", 2690),), False),
    ("Meieri, ost og egg", "Naturell yoghurt", (("1 kg", 3990), ("4 x 125 g", 2990)), True),
    ("Meieri, ost og egg", "Gresk yoghurt", (("500 g", 3790),), False),
    ("Meieri, ost og egg", "Vaniljeyoghurt", (("4 x 125 g", 3190),), False),
    ("Meieri, ost og egg", "Kvarg", (("300 g", 2590),), False),
    ("Meieri, ost og egg", "Cottage cheese", (("400 g", 3290),), False),
    ("Meieri, ost og egg", "Smør", (("250 g", 3490), ("500 g", 6290)), True),
    ("Meieri, ost og egg", "Meierismør usaltet", (("250 g", 3690),), False),
    ("Meieri, ost og egg", "Margarin", (("400 g", 2890),), False),
    ("Meieri, ost og egg", "Gulost", (("500 g", 7490), ("1 kg", 13990)), True),
    ("Meieri, ost og egg", "Mager gulost", (("500 g", 7290),), False),
    ("Meieri, ost og egg", "Revet ost", (("150 g", 3290), ("400 g", 6990)), False),
    ("Meieri, ost og egg", "Mozzarella", (("125 g", 2490),), True),
    ("Meieri, ost og egg", "Parmesan", (("150 g", 5990),), False),
    ("Meieri, ost og egg", "Fetaost", (("200 g", 3990),), False),
    ("Meieri, ost og egg", "Halloumi", (("200 g", 4490),), False),
    ("Meieri, ost og egg", "Kremost naturell", (("200 g", 3190),), False),
    ("Meieri, ost og egg", "Brunost", (("500 g", 8490),), False),
    ("Meieri, ost og egg", "Egg", (("6 pk", 3290), ("12 pk", 5490), ("18 pk", 7690)), True),
    # Pålegg
    ("Pålegg", "Kokt skinke", (("100 g", 2990),), False),
    ("Pålegg", "Hamburgerrygg", (("100 g", 3290),), False),
    ("Pålegg", "Salami", (("100 g", 3490),), False),
    ("Pålegg", "Kalkunfilet pålegg", (("100 g", 3190),), False),
    ("Pålegg", "Leverpostei", (("200 g", 2490),), False),
    ("Pålegg", "Makrell i tomat", (("170 g", 2690),), False),
    ("Pålegg", "Kaviar", (("185 g", 3190),), False),
    ("Pålegg", "Jordbærsyltetøy", (("400 g", 3990),), True),
    ("Pålegg", "Bringebærsyltetøy", (("400 g", 4190),), False),
    ("Pålegg", "Peanøttsmør", (("350 g", 4290),), True),
    ("Pålegg", "Hummus", (("200 g", 3290),), False),
    ("Pålegg", "Sjokoladepålegg", (("400 g", 4590),), False),
    # Bakeri og konditori
    ("Bakeri og konditori", "Grovbrød", (("750 g", 4290),), True),
    ("Bakeri og konditori", "Kneippbrød", (("750 g", 3990),), False),
    ("Bakeri og konditori", "Rugbrød", (("750 g", 4590),), False),
    ("Bakeri og konditori", "Speltbrød", (("600 g", 4990),), True),
    ("Bakeri og konditori", "Loff", (("500 g", 3290),), False),
    ("Bakeri og konditori", "Rundstykker", (("6 stk", 3490),), False),
    ("Bakeri og konditori", "Pitabrød", (("8 stk", 3990),), False),
    ("Bakeri og konditori", "Tortillalefser", (("8 stk", 3290),), False),
    ("Bakeri og konditori", "Hamburgerbrød", (("4 stk", 2990),), False),
    ("Bakeri og konditori", "Pølsebrød", (("10 stk", 2690),), False),
    ("Bakeri og konditori", "Knekkebrød", (("520 g", 4290),), True),
    ("Bakeri og konditori", "Kanelboller", (("4 stk", 4990),), False),
    ("Bakeri og konditori", "Baguette", (("1 stk", 2490),), False),
    # Frukt og grønt
    ("Frukt og grønt", "Bananer", (("1 kg", 2990), ("5 stk", 2490)), True),
    ("Frukt og grønt", "Epler", (("1 kg", 3490), ("6 stk", 3290)), True),
    ("Frukt og grønt", "Pærer", (("1 kg", 3990),), False),
    ("Frukt og grønt", "Appelsiner", (("1 kg", 3290),), False),
    ("Frukt og grønt", "Klementiner", (("1 kg", 3690),), False),
    ("Frukt og grønt", "Sitron", (("1 stk", 790), ("3 stk", 2190)), True),
    ("Frukt og grønt", "Lime", (("1 stk", 690), ("3 stk", 1990)), False),
    ("Frukt og grønt", "Avokado", (("1 stk", 1690), ("2 stk", 3290)), False),
    ("Frukt og grønt", "Druer grønne", (("500 g", 3990),), False),
    ("Frukt og grønt", "Blåbær", (("125 g", 3490),), False),
    ("Frukt og grønt", "Jordbær", (("400 g", 4990),), False),
    ("Frukt og grønt", "Agurk", (("1 stk", 1890),), True),
    ("Frukt og grønt", "Tomater", (("500 g", 2990),), True),
    ("Frukt og grønt", "Cherrytomater", (("250 g", 2690),), True),
    ("Frukt og grønt", "Paprika rød", (("1 stk", 1490), ("3 stk", 3990)), False),
    ("Frukt og grønt", "Paprika gul", (("1 stk", 1490),), False),
    ("Frukt og grønt", "Gulrøtter", (("750 g", 2290), ("1 kg", 2690)), True),
    ("Frukt og grønt", "Poteter", (("1 kg", 2290), ("2 kg", 3590)), True),
    ("Frukt og grønt", "Søtpotet", (("1 stk", 1990),), False),
    ("Frukt og grønt", "Løk gul", (("1 kg", 1990), ("3 stk", 1590)), True),
    ("Frukt og grønt", "Rødløk", (("500 g", 1990),), False),
    ("Frukt og grønt", "Vårløk", (("1 bunt", 1990),), False),
    ("Frukt og grønt", "Hvitløk", (("1 nett", 1590), ("1 stk", 990)), True),
    ("Frukt og grønt", "Ingefær", (("100 g", 1290),), False),
    ("Frukt og grønt", "Brokkoli", (("1 stk", 2490),), True),
    ("Frukt og grønt", "Blomkål", (("1 stk", 2990),), False),
    ("Frukt og grønt", "Hodekål", (("1 stk", 2590),), False),
    ("Frukt og grønt", "Rødkål", (("1 stk", 2790),), False),
    ("Frukt og grønt", "Squash", (("1 stk", 1990),), False),
    ("Frukt og grønt", "Aubergine", (("1 stk", 2190),), False),
    ("Frukt og grønt", "Sjampinjong", (("250 g", 2690),), False),
    ("Frukt og grønt", "Isbergsalat", (("1 stk", 2290),), False),
    ("Frukt og grønt", "Babyspinat", (("65 g", 2490),), True),
    ("Frukt og grønt", "Ruccola", (("65 g", 2490),), False),
    ("Frukt og grønt", "Salatmiks", (("150 g", 3290),), False),
    ("Frukt og grønt", "Persille", (("1 bunt", 2190),), False),
    ("Frukt og grønt", "Koriander", (("1 bunt", 2190),), False),
    ("Frukt og grønt", "Basilikum", (("1 stk", 2990),), False),
    ("Frukt og grønt", "Dill", (("1 bunt", 2190),), False),
    ("Frukt og grønt", "Purre", (("1 stk", 1990),), False),
    ("Frukt og grønt", "Selleri", (("1 stk", 2490),), False),
    ("Frukt og grønt", "Sukkererter", (("150 g", 2990),), False),
    ("Frukt og grønt", "Rødbeter", (("500 g", 2490),), False),
    ("Frukt og grønt", "Mango", (("1 stk", 2290),), False),
    # Fisk og sjømat
    ("Fisk og sjømat", "Laksefilet", (("400 g", 8990), ("800 g", 16490)), True),
    ("Fisk og sjømat", "Ørretfilet", (("400 g", 8490),), False),
    ("Fisk og sjømat", "Torskefilet", (("400 g", 8990),), False),
    ("Fisk og sjømat", "Seifilet", (("400 g", 6490),), False),
    ("Fisk og sjømat", "Hyse loins", (("400 g", 7990),), False),
    ("Fisk og sjømat", "Fiskekaker", (("500 g", 5490),), False),
    ("Fisk og sjømat", "Fiskeboller", (("540 g", 3990),), False),
    ("Fisk og sjømat", "Reker i lake", (("200 g", 5490),), False),
    ("Fisk og sjømat", "Røkt laks", (("200 g", 6990),), False),
    ("Fisk og sjømat", "Tunfisk i vann", (("3 x 160 g", 4490),), False),
    ("Fisk og sjømat", "Fiskegrateng", (("800 g", 6990),), False),
    # Kylling og kjøtt
    ("Kylling og kjøtt", "Kyllingfilet", (("400 g", 7990), ("1 kg", 15990)), True),
    ("Kylling og kjøtt", "Kyllinglårfilet", (("500 g", 7490),), False),
    ("Kylling og kjøtt", "Hel kylling", (("1,2 kg", 9990),), False),
    ("Kylling og kjøtt", "Kyllingkjøttdeig", (("400 g", 5490),), False),
    ("Kylling og kjøtt", "Kjøttdeig av storfe", (("400 g", 5990), ("1 kg", 13490)), True),
    ("Kylling og kjøtt", "Karbonadedeig", (("400 g", 6990),), False),
    ("Kylling og kjøtt", "Svinekoteletter", (("600 g", 8990),), False),
    ("Kylling og kjøtt", "Svinefilet", (("500 g", 9990),), False),
    ("Kylling og kjøtt", "Strimlet svinekjøtt", (("400 g", 6490),), False),
    ("Kylling og kjøtt", "Biff av storfe", (("300 g", 12990),), False),
    ("Kylling og kjøtt", "Lammekjøttdeig", (("400 g", 8990),), False),
    ("Kylling og kjøtt", "Bacon i skiver", (("140 g", 3490),), False),
    ("Kylling og kjøtt", "Wienerpølser", (("600 g", 5990),), False),
    ("Kylling og kjøtt", "Grillpølser", (("600 g", 5490),), False),
    ("Kylling og kjøtt", "Kjøttboller", (("600 g", 5990),), False),
    # Plantebasert
    ("Plantebasert", "Havredrikk", (("1 l", 2990),), True),
    ("Plantebasert", "Soyadrikk", (("1 l", 2890),), False),
    ("Plantebasert", "Plantebasert deig", (("400 g", 5990),), False),
    ("Plantebasert", "Tofu naturell", (("400 g", 3990),), True),
    ("Plantebasert", "Vegetarburger", (("4 stk", 5490),), False),
    ("Plantebasert", "Plantebasert yoghurt", (("400 g", 3290),), False),
    ("Plantebasert", "Falafel", (("300 g", 4290),), False),
    # Frossent
    ("Frossent", "Frosne erter", (("750 g", 3290),), False),
    ("Frossent", "Wokgrønnsaker", (("750 g", 3990),), False),
    ("Frossent", "Frossen spinat", (("450 g", 2990),), False),
    ("Frossent", "Frosne bringebær", (("500 g", 4990),), False),
    ("Frossent", "Frosne blåbær", (("500 g", 4990),), False),
    ("Frossent", "Pommes frites", (("1 kg", 3990),), False),
    ("Frossent", "Pizza margherita", (("1 stk", 4990),), False),
    ("Frossent", "Frossen laks", (("4 x 125 g", 9990),), False),
    ("Frossent", "Frossen torsk", (("4 x 125 g", 8990),), False),
    ("Frossent", "Iskrem vanilje", (("2 l", 5990),), False),
    # Tørrvarer
    ("Tørrvarer", "Spagetti", (("500 g", 1990), ("1 kg", 3490)), True),
    ("Tørrvarer", "Fullkornspasta", (("500 g", 2490),), True),
    ("Tørrvarer", "Penne", (("500 g", 2190),), False),
    ("Tørrvarer", "Makaroni", (("500 g", 1990),), False),
    ("Tørrvarer", "Eggnudler", (("250 g", 2490),), False),
    ("Tørrvarer", "Jasminris", (("1 kg", 3990),), False),
    ("Tørrvarer", "Basmatiris", (("1 kg", 4290),), True),
    ("Tørrvarer", "Couscous", (("500 g", 2790),), False),
    ("Tørrvarer", "Bulgur", (("500 g", 2990),), False),
    ("Tørrvarer", "Røde linser", (("400 g", 2990),), True),
    ("Tørrvarer", "Kikerter", (("410 g", 1590),), True),
    ("Tørrvarer", "Kidneybønner", (("410 g", 1590),), False),
    ("Tørrvarer", "Hakkede tomater", (("400 g", 1490), ("3 x 400 g", 3990)), True),
    ("Tørrvarer", "Tomatpuré", (("200 g", 1890),), False),
    ("Tørrvarer", "Kokosmelk", (("400 ml", 2290),), True),
    ("Tørrvarer", "Mais", (("3 x 160 g", 3290),), False),
    ("Tørrvarer", "Havregryn", (("1 kg", 2590),), True),
    ("Tørrvarer", "Kaffe filtermalt", (("250 g", 5490), ("500 g", 9990)), True),
    ("Tørrvarer", "Te svart", (("20 pose", 2990),), False),
    ("Tørrvarer", "Grønn te", (("20 pose", 3290),), False),
    ("Tørrvarer", "Kakao", (("250 g", 4290),), False),
    ("Tørrvarer", "Honning", (("350 g", 5490),), True),
    ("Tørrvarer", "Peanøtter usaltet", (("300 g", 3490),), False),
    ("Tørrvarer", "Mandler", (("200 g", 4990),), True),
    ("Tørrvarer", "Solsikkekjerner", (("250 g", 2990),), False),
    # Bakevarer og matlaging
    ("Bakevarer og matlaging", "Hvetemel", (("1 kg", 1990), ("2 kg", 3290)), True),
    ("Bakevarer og matlaging", "Sammalt hvete", (("1 kg", 2490),), False),
    ("Bakevarer og matlaging", "Sukker", (("1 kg", 2390),), False),
    ("Bakevarer og matlaging", "Melis", (("500 g", 2290),), False),
    ("Bakevarer og matlaging", "Tørrgjær", (("3 x 12 g", 1990),), False),
    ("Bakevarer og matlaging", "Bakepulver", (("150 g", 1990),), False),
    ("Bakevarer og matlaging", "Olivenolje", (("0,5 l", 7990), ("1 l", 14490)), True),
    ("Bakevarer og matlaging", "Rapsolje", (("1 l", 4290),), False),
    ("Bakevarer og matlaging", "Salt", (("1 kg", 1490),), False),
    ("Bakevarer og matlaging", "Flaksalt", (("250 g", 3490),), False),
    ("Bakevarer og matlaging", "Sort pepper", (("50 g", 3290),), False),
    ("Bakevarer og matlaging", "Paprikapulver", (("50 g", 2490),), False),
    ("Bakevarer og matlaging", "Spisskummen", (("50 g", 2690),), False),
    ("Bakevarer og matlaging", "Karri", (("50 g", 2490),), False),
    ("Bakevarer og matlaging", "Kanel", (("50 g", 2490),), False),
    ("Bakevarer og matlaging", "Oregano", (("10 g", 2290),), False),
    ("Bakevarer og matlaging", "Buljongterning grønnsak", (("6 stk", 2290),), False),
    ("Bakevarer og matlaging", "Kyllingkraft", (("0,5 l", 3490),), False),
    ("Bakevarer og matlaging", "Soyasaus", (("250 ml", 3290),), False),
    ("Bakevarer og matlaging", "Balsamicoeddik", (("250 ml", 3990),), False),
    ("Bakevarer og matlaging", "Sennep", (("490 g", 2790),), False),
    ("Bakevarer og matlaging", "Ketchup", (("1 kg", 3990),), False),
    ("Bakevarer og matlaging", "Majones", (("400 g", 3990),), False),
    ("Bakevarer og matlaging", "Pesto", (("190 g", 3990),), False),
    ("Bakevarer og matlaging", "Tacokrydder", (("28 g", 1290),), False),
    ("Bakevarer og matlaging", "Tacosaus", (("230 g", 2490),), False),
    ("Bakevarer og matlaging", "Rød karripasta", (("110 g", 3290),), False),
    # Frokostblandinger og müsli
    ("Frokostblandinger og müsli", "Müsli uten tilsatt sukker", (("750 g", 4990),), True),
    ("Frokostblandinger og müsli", "Granola", (("500 g", 4790),), False),
    ("Frokostblandinger og müsli", "Cornflakes", (("500 g", 3490),), False),
    ("Frokostblandinger og müsli", "Havreringer", (("575 g", 4290),), False),
    # Middager og tilbehør
    ("Middager og tilbehør", "Pizzabunn", (("2 stk", 3290),), False),
    ("Middager og tilbehør", "Lasagneplater", (("500 g", 2990),), False),
    ("Middager og tilbehør", "Ferdig tomatsaus", (("500 g", 3490),), False),
    ("Middager og tilbehør", "Tacoskjell", (("12 stk", 2990),), False),
    ("Middager og tilbehør", "Potetmos pulver", (("3 x 100 g", 3290),), False),
    ("Middager og tilbehør", "Brun saus mix", (("3 pose", 2490),), False),
    ("Middager og tilbehør", "Fiskesuppe pulver", (("2 pose", 2690),), False),
    ("Middager og tilbehør", "Wokssaus", (("250 g", 3290),), False),
    # Drikke
    ("Drikke", "Appelsinjuice", (("1 l", 3290), ("1,75 l", 4990)), True),
    ("Drikke", "Eplejuice", (("1 l", 2990),), True),
    ("Drikke", "Mineralvann naturell", (("1,5 l", 1990),), False),
    ("Drikke", "Mineralvann sitron", (("1,5 l", 2190),), False),
    ("Drikke", "Iste fersken", (("1,5 l", 2990),), False),
    ("Drikke", "Saft solbær", (("1 l", 3990),), False),
    ("Drikke", "Alkoholfritt øl", (("6 x 330 ml", 8990),), False),
    # Snacks og godteri
    ("Snacks og godteri", "Potetgull salt", (("250 g", 3490),), False),
    ("Snacks og godteri", "Tortillachips", (("200 g", 2990),), False),
    ("Snacks og godteri", "Popcorn", (("90 g", 1990),), False),
    ("Snacks og godteri", "Melkesjokolade", (("200 g", 3990),), False),
    ("Snacks og godteri", "Mørk sjokolade", (("100 g", 3290),), True),
    ("Snacks og godteri", "Gelégodteri", (("300 g", 3490),), False),
    ("Snacks og godteri", "Nøtteblanding", (("300 g", 4990),), False),
    # Iskrem, dessert og kjeks
    ("Iskrem, dessert og kjeks", "Havrekjeks", (("400 g", 3290),), False),
    ("Iskrem, dessert og kjeks", "Sjokoladekjeks", (("300 g", 3490),), False),
    ("Iskrem, dessert og kjeks", "Vaniljesaus", (("0,5 l", 3290),), False),
    ("Iskrem, dessert og kjeks", "Sjokoladepudding", (("4 x 100 g", 3490),), False),
    # Hus og hjem
    ("Hus og hjem", "Toalettpapir", (("8 rull", 6990), ("16 rull", 12990)), False),
    ("Hus og hjem", "Tørkepapir", (("4 rull", 4990),), False),
    ("Hus og hjem", "Oppvaskmiddel", (("500 ml", 3290),), False),
    ("Hus og hjem", "Oppvaskmaskintabletter", (("40 stk", 9990),), False),
    ("Hus og hjem", "Tøyvask flytende", (("1,5 l", 8990),), False),
    ("Hus og hjem", "Søppelposer", (("20 stk", 3490),), False),
    ("Hus og hjem", "Bakepapir", (("1 rull", 2990),), False),
    ("Hus og hjem", "Aluminiumsfolie", (("1 rull", 3490),), False),
    ("Hus og hjem", "Fryseposer", (("50 stk", 2990),), False),
    ("Hus og hjem", "Oppvaskbørste", (("1 stk", 2990),), False),
    ("Hus og hjem", "Kluter", (("5 stk", 3990),), False),
    # Personlig pleie
    ("Personlig pleie", "Tannkrem", (("75 ml", 3490),), False),
    ("Personlig pleie", "Sjampo", (("250 ml", 4490),), False),
    ("Personlig pleie", "Håndsåpe", (("300 ml", 3290),), False),
    ("Personlig pleie", "Dusjsåpe", (("250 ml", 3990),), False),
    ("Personlig pleie", "Bomullspads", (("80 stk", 2490),), False),
    # Baby og barn
    ("Baby og barn", "Bleier str 5", (("40 stk", 15990),), False),
    ("Baby og barn", "Våtservietter", (("3 x 64 stk", 6990),), False),
    ("Baby og barn", "Barnegrøt havre", (("480 g", 4990),), True),
    ("Baby og barn", "Smoothie mango klemmepose", (("4 x 90 g", 4490),), False),
    # Blomster og planter
    ("Blomster og planter", "Tulipaner", (("10 stk", 9990),), False),
    ("Blomster og planter", "Potteplante liten", (("1 stk", 12990),), False),
    # Andre produkter (merchandising tree: maps to Dept.OTHER)
    ("Andre produkter", "Stearinlys", (("10 stk", 4990),), False),
    ("Andre produkter", "Servietter", (("50 stk", 2990),), False),
)

# Bases that a household buys on most orders, with per-order purchase probability.
_STAPLE_PROBABILITY: Final[dict[str, float]] = {
    "Lettmelk 1,75 l": 0.95,
    "Helmelk 1 l": 0.55,
    "Egg 12 pk": 0.80,
    "Smør 500 g": 0.35,
    "Gulost 1 kg": 0.40,
    "Naturell yoghurt 1 kg": 0.65,
    "Grovbrød 750 g": 0.90,
    "Knekkebrød 520 g": 0.30,
    "Bananer 1 kg": 0.90,
    "Epler 1 kg": 0.70,
    "Agurk 1 stk": 0.85,
    "Tomater 500 g": 0.60,
    "Gulrøtter 1 kg": 0.55,
    "Poteter 2 kg": 0.45,
    "Løk gul 1 kg": 0.40,
    "Paprika rød 3 stk": 0.55,
    "Appelsinjuice 1,75 l": 0.60,
    "Kaffe filtermalt 500 g": 0.45,
    "Havregryn 1 kg": 0.35,
    "Toalettpapir 16 rull": 0.20,
    "Kokt skinke 100 g": 0.50,
    "Leverpostei 200 g": 0.45,
    "Jordbærsyltetøy 400 g": 0.25,
    "Spagetti 1 kg": 0.30,
    "Hakkede tomater 3 x 400 g": 0.30,
    "Klementiner 1 kg": 0.40,
    "Kneippbrød 750 g": 0.35,
    "Kremfløte 0,3 l": 0.30,
    "Rømme 0,3 l": 0.30,
    "Havredrikk 1 l": 0.40,
}

_PROTEINS: Final[tuple[tuple[str, str, str], ...]] = (
    # (title word, product base, kind)
    ("laks", "Laksefilet 400 g", "fisk"),
    ("ørret", "Ørretfilet 400 g", "fisk"),
    ("torsk", "Torskefilet 400 g", "fisk"),
    ("sei", "Seifilet 400 g", "fisk"),
    ("hyse", "Hyse loins 400 g", "fisk"),
    ("fiskekaker", "Fiskekaker 500 g", "fisk"),
    ("kylling", "Kyllingfilet 400 g", "kylling"),
    ("kyllinglår", "Kyllinglårfilet 500 g", "kylling"),
    ("kjøttdeig", "Kjøttdeig av storfe 400 g", "kjøttdeig"),
    ("kjøttboller", "Kjøttboller 600 g", "kjøttdeig"),
    ("svinefilet", "Svinefilet 500 g", "svin"),
    ("svinekoteletter", "Svinekoteletter 600 g", "svin"),
    ("biff", "Biff av storfe 300 g", "storfe"),
    ("lammekjøttdeig", "Lammekjøttdeig 400 g", "lam og kje"),
    ("pølser", "Wienerpølser 600 g", "pølse"),
    ("bacon", "Bacon i skiver 140 g", "bacon"),
    ("tofu", "Tofu naturell 400 g", "vegetar"),
    ("kikerter", "Kikerter 410 g", "vegetar"),
    ("linser", "Røde linser 400 g", "vegetar"),
    ("halloumi", "Halloumi 200 g", "vegetar"),
)

_METHODS: Final[tuple[str, ...]] = (
    "Ovnsbakt",
    "Stekt",
    "Grillet",
    "Rask",
    "Kremet",
    "Krydret",
    "Enkel",
    "Hverdags",
)

_SIDES: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("med poteter og agurksalat", ("Poteter 1 kg", "Agurk 1 stk", "Dill 1 bunt")),
    ("med ris og brokkoli", ("Jasminris 1 kg", "Brokkoli 1 stk")),
    ("med pasta og tomatsaus", ("Penne 500 g", "Hakkede tomater 400 g", "Basilikum 1 stk")),
    ("med søtpotet og salat", ("Søtpotet 1 stk", "Salatmiks 150 g")),
    ("i karri med kokosmelk", ("Kokosmelk 400 ml", "Rød karripasta 110 g", "Jasminris 1 kg")),
    ("med couscous og grønnsaker", ("Couscous 500 g", "Squash 1 stk", "Paprika rød 1 stk")),
    ("i tortilla med salsa", ("Tortillalefser 8 stk", "Tomater 500 g", "Rødløk 500 g")),
    ("med nudler og wokgrønnsaker", ("Eggnudler 250 g", "Wokgrønnsaker 750 g", "Soyasaus 250 ml")),
    ("med rotgrønnsaker", ("Gulrøtter 750 g", "Rødbeter 500 g", "Poteter 1 kg")),
    ("med bulgur og fetaost", ("Bulgur 500 g", "Fetaost 200 g", "Cherrytomater 250 g")),
    ("med erter og potetmos", ("Frosne erter 750 g", "Poteter 1 kg", "Smør 250 g")),
    ("og spinat i form", ("Babyspinat 65 g", "Matfløte 0,3 l", "Revet ost 150 g")),
)

# Pantry ingredients recipes reference: (product base or None, name, unit, is_basic)
_PANTRY: Final[tuple[tuple[str | None, str, str], ...]] = (
    ("Olivenolje 0,5 l", "olivenolje", "ss"),
    ("Salt 1 kg", "salt", "klype"),
    ("Sort pepper 50 g", "pepper", "klype"),
    ("Hvitløk 1 nett", "hvitløk", "fedd"),
    ("Løk gul 3 stk", "løk", "stk"),
    ("Sitron 1 stk", "sitron", "stk"),
    ("Smør 250 g", "smør", "ss"),
    ("Paprikapulver 50 g", "paprikapulver", "ts"),
    ("Spisskummen 50 g", "spisskummen", "ts"),
    ("Persille 1 bunt", "persille", "håndfull"),
    ("Koriander 1 bunt", "koriander", "håndfull"),
    ("Rømme 0,3 l", "rømme", "dl"),
    ("Kyllingkraft 0,5 l", "kraft", "dl"),
    (None, "vann", "dl"),
    (None, "sukker", "ts"),
    (None, "hvetemel", "ss"),
)


@dataclass(frozen=True, slots=True)
class _Product:
    ref: str
    name: str
    category: str
    unit_price_minor: int
    is_organic: bool


def _price_jitter(rng: Random, base: int) -> int:
    """Return a price near ``base`` ending in 90 øre."""
    factor = rng.uniform(0.88, 1.12)
    kroner = max(1, round(base * factor / 100))
    return kroner * 100 - 10


def _build_products(rng: Random) -> list[_Product]:
    products: list[_Product] = []
    seq = 1001
    for category, base, sizes, organic_ok in _CATALOGUE:
        for size, price in sizes:
            products.append(
                _Product(f"p{seq}", f"{base} {size}", category, _price_jitter(rng, price), False)
            )
            seq += 1
            if organic_ok:
                products.append(
                    _Product(
                        f"p{seq}",
                        f"Økologisk {base[0].lower()}{base[1:]} {size}",
                        category,
                        _price_jitter(rng, round(price * 1.3)),
                        True,
                    )
                )
                seq += 1
    return products


def _ingredient(ref: str, name: str, unit: str, qty: int, basic: bool) -> dict[str, Any]:
    return {
        "ref": ref,
        "name": name,
        "portion_quantity_milli": qty,
        "unit": unit,
        "is_basic": basic,
    }


def _build_recipes(rng: Random, by_name: dict[str, _Product]) -> list[dict[str, Any]]:
    recipes: list[dict[str, Any]] = []
    combos = [(p, s) for p in range(len(_PROTEINS)) for s in range(len(_SIDES))]
    rng.shuffle(combos)
    seen_titles: set[str] = set()
    seq = 1
    missing_seq = [9001]

    def resolve(base: str | None) -> str:
        if base is not None and base in by_name:
            return by_name[base].ref
        # Ingredient with no catalogue match: ref outside the product table.
        missing_seq[0] += 1
        return f"p{missing_seq[0] - 1}"

    for p_idx, s_idx in combos:
        if len(recipes) == 72:
            break
        word, protein_base, kind = _PROTEINS[p_idx]
        side_title, side_bases = _SIDES[s_idx]
        method = _METHODS[rng.randrange(len(_METHODS))]
        title = f"{method} {word} {side_title}"
        if title in seen_titles:
            continue
        seen_titles.add(title)

        ingredients: list[dict[str, Any]] = []
        protein_name = protein_base.rsplit(" ", 2)[0].lower()
        ingredients.append(
            _ingredient(resolve(protein_base), protein_name, "g", rng.randrange(90, 200), False)
        )
        for side in side_bases:
            unit = "g" if side.endswith((" g", " kg")) else "stk"
            qty = rng.randrange(40, 160) if unit == "g" else rng.randrange(100, 600)
            ingredients.append(
                _ingredient(resolve(side), side.rsplit(" ", 2)[0].lower(), unit, qty, False)
            )
        for base, name, unit in rng.sample(list(_PANTRY), rng.randrange(2, 8)):
            basic = base is None or unit in ("klype", "ss", "ts")
            ingredients.append(
                _ingredient(resolve(base), name, unit, rng.randrange(50, 1000), basic)
            )
        # Some recipes name ingredients that are not sold as a catalogue product at all.
        for _ in range(rng.randrange(0, 4)):
            herb = f"krydderurt {rng.randrange(1, 9)}"
            ingredients.append(_ingredient(resolve(None), herb, "ts", rng.randrange(50, 500), True))

        kinds: list[str] = []
        if rng.random() < 0.8:
            kinds.append(kind)
            if rng.random() < 0.07:
                kinds.append("grønnsaker")
        recipes.append(
            {
                "ref": f"fixture:r{seq:03d}",
                "title": title,
                "provider_name": RECIPE_CREATORS[rng.randrange(len(RECIPE_CREATORS))],
                "kinds": kinds,
                "ingredients": ingredients,
            }
        )
        seq += 1
    return recipes


def _order_dates(rng: Random) -> list[date]:
    """Mostly weekly Friday orders with skipped weeks and occasional day shifts."""
    dates: list[date] = []
    friday = FIRST_ORDER_ON
    for _ in range(N_ORDERS):
        shift = 0
        roll = rng.random()
        if roll < 0.08:
            shift = -1
        elif roll < 0.14:
            shift = 1
        elif roll < 0.17:
            shift = -2
        elif roll < 0.19:
            shift = 2
        dates.append(friday + timedelta(days=shift))
        friday += timedelta(days=14 if rng.random() < 0.18 else 7)
    return dates


def _line(rng: Random, product: _Product, quantity_milli: int) -> dict[str, Any]:
    gross = product.unit_price_minor * quantity_milli // 1000
    discounted = rng.random() < 0.1
    if discounted:
        gross = gross * rng.randrange(70, 91) // 100
    return {
        "ref": product.ref,
        "name_at_purchase": product.name,
        "quantity_milli": quantity_milli,
        "gross_minor": gross,
        "had_discount": discounted,
        "category_path": [product.category],
    }


def _quantity(rng: Random) -> int:
    roll = rng.random()
    if roll < 0.80:
        return 1000
    if roll < 0.93:
        return 2000
    if roll < 0.98:
        return 3000
    return 4000


def generate(seed: int = SEED) -> dict[str, Any]:
    rng = Random(seed)  # noqa: S311
    products = _build_products(rng)
    by_name = {p.name: p for p in products}
    by_ref = {p.ref: p for p in products}
    recipes = _build_recipes(rng, by_name)
    staples = [(by_name[name], prob) for name, prob in _STAPLE_PROBABILITY.items()]
    staple_refs = {p.ref for p, _ in staples}
    others = [p for p in products if p.ref not in staple_refs]

    orders: list[dict[str, Any]] = []
    for idx, on in enumerate(_order_dates(rng), start=1):
        chosen: dict[str, int] = {}
        for product, prob in staples:
            if rng.random() < prob:
                chosen[product.ref] = _quantity(rng)

        n_recipes = rng.choices((0, 1, 2, 3, 4, 5), weights=(2, 6, 8, 14, 6, 4))[0]
        order_recipes = rng.sample(recipes, n_recipes)
        for rec in order_recipes:
            for ing in rec["ingredients"]:
                ref = str(ing["ref"])
                if ref in by_ref and not ing["is_basic"]:
                    chosen.setdefault(ref, 1000)

        target_lines = rng.randrange(58, 92)
        while len(chosen) < target_lines:
            product = others[rng.randrange(len(others))]
            chosen.setdefault(product.ref, _quantity(rng))

        lines = [_line(rng, by_ref[ref], qty) for ref, qty in chosen.items()]
        rng.shuffle(lines)

        removals: list[dict[str, Any]] = []
        if rng.random() < 0.45:
            n_rm = rng.choices((1, 2, 3, 4), weights=(10, 3, 2, 1))[0]
            for product in rng.sample([p for p in others if p.ref not in chosen], n_rm):
                qty = rng.choice((1000, 1000, 2000, 3000))
                removals.append(
                    {
                        "ref": product.ref,
                        "removed_quantity_milli": qty,
                        "removed_gross_minor": product.unit_price_minor * qty // 1000,
                        "origin": "post_checkout",
                    }
                )

        # Some orders also remove part of a line that is still delivered.
        if idx % 12 == 7:
            kept = by_ref[str(lines[0]["ref"])]
            removals.append(
                {
                    "ref": kept.ref,
                    "removed_quantity_milli": 1000,
                    "removed_gross_minor": kept.unit_price_minor,
                    "origin": "post_checkout",
                }
            )

        line_sum = sum(int(ln["gross_minor"]) for ln in lines)
        rebate = line_sum * rng.randrange(0, 70) // 1000
        local_minutes = rng.randrange(7 * 60, 19 * 60)
        occurred_at = datetime(on.year, on.month, on.day, tzinfo=UTC) + timedelta(
            minutes=local_minutes - 60
        )
        orders.append(
            {
                "external_ref": f"SYN{idx:04d}",
                "occurred_on": on.isoformat(),
                "occurred_at": occurred_at.strftime("%Y-%m-%dT%H:%M:00Z"),
                "total_minor": line_sum - rebate,
                "lines": lines,
                "removals": removals,
                "recipes": [
                    {
                        "recipe_ref": rec["ref"],
                        "title_at_purchase": rec["title"],
                        "provider_name": rec["provider_name"],
                    }
                    for rec in order_recipes
                ],
            }
        )

    return {
        "schema_version": 1,
        "currency": CURRENCY,
        "orders": orders,
        "products": [
            {
                "ref": p.ref,
                "name": p.name,
                "category_path": [p.category],
                "unit_price_minor": p.unit_price_minor,
                "is_organic": p.is_organic,
            }
            for p in products
        ],
        "recipes": recipes,
    }


def render(dataset: dict[str, Any]) -> str:
    return json.dumps(dataset, ensure_ascii=False, indent=1) + "\n"


def stats(dataset: dict[str, Any]) -> dict[str, Any]:
    orders: list[dict[str, Any]] = dataset["orders"]
    products: list[dict[str, Any]] = dataset["products"]
    recipes: list[dict[str, Any]] = dataset["recipes"]
    days = [date.fromisoformat(o["occurred_on"]) for o in orders]
    gaps = [(b - a).days for a, b in itertools.pairwise(days)]
    totals = [o["total_minor"] for o in orders]
    return {
        "orders": len(orders),
        "products": len(products),
        "recipes": len(recipes),
        "first_order": days[0].isoformat(),
        "last_order": days[-1].isoformat(),
        "friday_share": round(sum(d.weekday() == 4 for d in days) / len(days), 3),
        "gaps_not_7d_share": round(sum(g != 7 for g in gaps) / len(gaps), 3),
        "max_min_total_ratio": round(max(totals) / min(totals), 2),
        "removals": sum(len(o["removals"]) for o in orders),
        "median_lines_per_order": median(len(o["lines"]) for o in orders),
        "order_recipe_links": sum(len(o["recipes"]) for o in orders),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--check", action="store_true", help="fail if --out is stale")
    parser.add_argument("--stats", action="store_true", help="print summary statistics")
    args = parser.parse_args(argv)

    dataset = generate(args.seed)
    text = render(dataset)
    if args.stats:
        print(json.dumps(stats(dataset), indent=2))
    if args.check:
        current = args.out.read_text(encoding="utf-8") if args.out.exists() else ""
        if current != text:
            print(f"{args.out} is stale; rerun tools/gen_synthetic_fixture.py", file=sys.stderr)
            return 1
        return 0
    if not args.stats:
        args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
