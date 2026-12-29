"""Dietary filter for coupon titles/descriptions.

Rules are plain keyword heuristics over the coupon text, evaluated in a fixed
order (first match wins):

1. user ``deny`` words/phrases, then user ``allow`` words/phrases (``diet.toml``, whole-word match);
2. plant-based *components* ("vegan mayo", "vegetable broth") are set aside first so they cannot
   mask the main ingredient ("Chicken with Vegan Mayo" is meat); explicit plant-based qualifiers
   ("vegan", "Beyond Meat", "plant-based chicken", ...) then allow; generic vegetarian/meatless
   qualifiers ("vegetarian", "MorningStar", "Quorn") allow only for ``vegetarian``; for
   ``lacto-vegetarian`` they still run the egg checks and need "egg-free"/"eggless" to be allowed;
3. meat-based broth, meat/seafood departments, meat keywords and meat-only brands;
4. hidden animal ingredients (anchovy sauces, gelatin, lard);
5. savoury dishes that look like desserts ("pot pie");
6. profile-specific egg/dairy/dessert rules (egg dishes/eggs named in the title are denied before
   desserts are allowed);
7. dishes that often hide meat, broth, lard or egg -> ``review``;
8. dairy (allowed), then a set-aside plant-based component, then everything else (allowed).

``review`` items are skipped unless ``include_review`` is set, so uncertain
coupons are never clipped by accident.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from kroger_cli import config as cfg
from kroger_cli.errors import ConfigError

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised only on Python < 3.11
    import tomli as tomllib

DietStatus = Literal["allow", "deny", "review"]

PROFILES = ("lacto-vegetarian", "vegetarian", "vegan", "none")
DEFAULT_PROFILE = "lacto-vegetarian"


@dataclass(frozen=True)
class DietConfig:
    profile: str = DEFAULT_PROFILE
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    include_review: bool = False
    source: str | None = None  # path of the diet.toml that was loaded, if any

    def __post_init__(self):
        if self.profile not in PROFILES:
            raise ConfigError(f"Unknown diet profile {self.profile!r}. Expected one of: {', '.join(PROFILES)}")

    def to_dict(self) -> dict:
        return {"profile": self.profile, "allow": list(self.allow), "deny": list(self.deny),
                "include_review": self.include_review, "source": self.source}


@dataclass(frozen=True)
class DietVerdict:
    status: DietStatus
    reason: str
    matched_rule: str | None = None

    def to_dict(self) -> dict:
        return {"status": self.status, "reason": self.reason, "matched_rule": self.matched_rule}


# ------------------------------------------------------------------ text matching


def normalize(text: str) -> str:
    """Lowercase, unify apostrophes, and collapse punctuation to single spaces."""
    text = (text or "").lower().replace("\u2019", "'").replace("\u2018", "'")
    text = re.sub(r"[^a-z0-9'&]+", " ", text)
    return f" {' '.join(text.split())} "


@dataclass(frozen=True)
class _Terms:
    """Whole-word keyword set (optional plural ``s``/``es`` suffix)."""

    words: Sequence[str]
    pattern: re.Pattern = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        alts = sorted({normalize(w).strip() for w in self.words} - {""}, key=len, reverse=True)
        # "-es" plurals only after s/x/z/ch/sh/o, so "cod" never matches "codes".
        es = "|".join(re.escape(a) for a in alts if re.search(r"(s|x|z|ch|sh|o)$", a)) or "(?!)"
        plain = "|".join(re.escape(a) for a in alts if not re.search(r"(s|x|z|ch|sh|o)$", a)) or "(?!)"
        object.__setattr__(self, "pattern",
                           re.compile(rf"(?<![a-z0-9'])(?:({es})(?:e?s)?|({plain})s?)(?![a-z0-9])"))

    def find(self, text: str) -> str | None:
        match = self.pattern.search(text)
        return (match.group(1) or match.group(2)) if match else None


def _terms(*words: str) -> _Terms:
    return _Terms(words)


VEGAN_QUALIFIERS = _terms(
    "vegan", "plant based", "plant-based", "plantbased", "100% plant", "impossible", "beyond meat",
    "beyond burger", "beyond beef", "beyond sausage", "beyond chicken", "beyond steak", "beyond meatball",
    "gardein", "tofurky", "vegan mayo", "just egg",
)
EGG_FREE = _terms("eggless", "egg free", "egg-free")
VEGETARIAN_QUALIFIERS = _terms(
    "vegetarian", "veggie burger", "veggie sausage", "veggie bacon", "veggie crumbles", "veggie patty",
    "veggie patties", "meatless", "meat free", "meat-free", "meat alternative", "meat substitute",
    "morningstar", "morningstar farms", "boca", "lightlife", "quorn", "field roast",
)

MEAT_BROTH = re.compile(
    r"(?<![a-z])(meat|chicken|beef|bone|turkey|pork|ham|fish|seafood|shrimp|lobster|crab|clam|oxtail)"
    r" (broth|stock|bouillon|base|consomme)s?(?![a-z])"
)
VEG_BROTH = re.compile(r"(?<![a-z])(vegetable|veggie|mushroom) (broth|stock|bouillon|base)s?(?![a-z])")
# A plant-based qualifier attached to a condiment/component describes only that component.
PLANT_COMPONENT = re.compile(
    r"(?<![a-z])(?:vegan|plant based|plantbased) (?:mayo|mayonnaise|aioli|butter|cheese|cream cheese|sour cream|"
    r"cream|creamer|milk|yogurt|dressing|sauce|gravy|spread|ranch|broth|stock|bouillon)s?(?![a-z])"
)
GENERIC_BROTH = _terms("broth", "bouillon")

MEAT_DEPARTMENTS = _terms("meat", "meats", "seafood", "poultry", "fish", "deli meat", "butcher")
MEAT_KEYWORDS = _terms(
    "beef", "chicken", "turkey", "pork", "bacon", "ham", "sausage", "pepperoni", "salami", "steak", "lamb",
    "veal", "venison", "shrimp", "salmon", "tuna", "crab", "lobster", "fish", "seafood", "jerky", "wings",
    "ribs", "brisket", "prosciutto", "chorizo", "hot dog", "bratwurst", "brat", "meatball", "deli meat",
    "meat", "lunchmeat", "lunch meat", "pastrami", "bologna", "kielbasa", "andouille", "pancetta", "salumi",
    "frankfurter", "wiener", "spam", "carnitas", "barbacoa", "al pastor", "birria", "gyro", "pulled pork",
    "sardine", "clam", "oyster", "scallop", "mussel", "squid", "calamari", "octopus", "cod", "tilapia",
    "pollock", "catfish", "crawfish", "halibut", "trout", "bison", "mutton", "chicharron",
    "pork rind", "shepherd's pie", "cottage pie", "chicken thigh", "filet mignon", "sirloin",
    "ribeye", "tenderloin", "roast beef", "corned beef", "pot roast", "meatloaf",
    # Brands that sell (almost) only meat, poultry or seafood.
    "tyson", "oscar mayer", "hormel", "johnsonville", "jimmy dean", "hillshire", "hillshire farm", "ball park",
    "perdue", "smithfield", "starkist", "bumble bee", "chicken of the sea", "butterball", "boar's head",
    "hebrew national", "foster farms", "applegate", "land o frost", "sugardale", "armour star", "eckrich",
)
HIDDEN_SEAFOOD = _terms(
    "worcestershire", "caesar", "fish sauce", "oyster sauce", "anchovy", "anchovies", "bonito", "dashi",
)
GELATIN = _terms("gelatin", "gelatine", "jell o", "jello", "marshmallow", "gummy", "gummies", "gummi", "peeps")
ANIMAL_FAT = _terms("lard", "tallow", "suet", "schmaltz", "manteca")
SAVOURY_PASTRY = _terms("pot pie", "meat pie", "empanada")

DESSERTS = _terms(
    "cake", "cookie", "cookies", "brownie", "brownies", "cupcake", "muffin", "pastry", "pastries", "donut",
    "doughnut", "pie", "tiramisu", "custard", "cheesecake", "waffle", "pancake", "cinnamon roll", "brioche",
    "danish", "croissant", "eclair", "cannoli", "pudding", "flan", "macaron", "biscotti", "scone",
)
EGG_DISHES = _terms(
    "mayo", "mayonnaise", "aioli", "miracle whip", "tartar sauce", "hollandaise", "carbonara", "egg noodle",
    "egg pasta", "omelet", "omelette", "quiche", "frittata", "deviled egg", "egg salad", "egg bite",
    "scrambled egg", "egg roll", "egg drop", "eggnog", "egg nog", "egg white", "egg beaters", "egg sandwich",
    "egg & cheese", "egg and cheese", "breakfast sandwich",
)
SHELL_EGGS = _terms(
    "eggs", "large eggs", "dozen eggs", "cage free eggs", "brown eggs", "eggland's best", "egglands best",
    "pete and gerry's", "happy egg", "pasture raised eggs", "liquid egg",
)
BARE_EGG = _terms("egg")
EGG_REVIEW = _terms("ranch")

DAIRY = _terms(
    "milk", "cheese", "yogurt", "yoghurt", "butter", "ghee", "cream", "paneer", "queso", "ice cream",
    "sour cream", "cottage cheese", "cream cheese", "kefir", "whey", "casein", "half & half", "half and half",
    "creamer", "mozzarella", "cheddar", "parmesan",
)
NON_DAIRY_PHRASES = re.compile(
    r" (peanut|almond|cashew|sunflower|nut|cocoa|apple|shea|soy|oat|rice|coconut|hemp|pea) "
    r"(butter|milk|cream|yogurt|creamer|cheese)s? | cream of tartar | cream soda | non dairy | dairy free "
)
VEGAN_EXTRA = _terms("honey", "beeswax", "carmine", "shellac")

REVIEW_DISHES = _terms(
    "chili", "ramen", "pho", "refried beans", "refried bean", "french onion soup", "tortilla soup", "pad thai",
    "fried rice", "soup", "stew", "gumbo", "chowder", "bisque", "tamale", "lasagna", "dumpling", "potsticker",
    "fruit snacks", "baked beans", "pozole", "menudo", "tom yum", "curry paste", "lo mein",
)
CHILI_CONDIMENT = re.compile(
    r" (sweet )?chili (powder|sauce|flake|pepper|seasoning|oil|lime|crisp|garlic|paste)s? |"
    r" (sweet|thai) chili "
)


# ------------------------------------------------------------------ classification


def _user_hit(text: str, entries: Iterable[str]) -> str | None:
    """First entry found as a whole word/phrase, so ``deny=["ham"]`` never matches "graham"."""
    for entry in entries:
        if normalize(entry).strip() and _Terms((entry,)).find(text):
            return entry
    return None


def classify_item(title: str, description: str = "", brand: str = "", categories: Iterable[str] = (),
                  departments: Iterable[str] = (), *, config: DietConfig | None = None) -> DietVerdict:
    """Classify one product/coupon for ``config.profile`` (default lacto-vegetarian)."""
    config = config or DietConfig()
    profile = config.profile
    text = normalize(" ".join(str(part) for part in (title, description, brand) if part))
    dept = normalize(" ".join(str(part) for part in (*categories, *departments) if part))
    full = f"{text}{dept}"

    hit = _user_hit(full, config.deny)
    if hit:
        return DietVerdict("deny", f"matches your deny list ({hit})", f"user-deny:{hit}")
    if profile == "none":
        return DietVerdict("allow", "no dietary filter", None)
    hit = _user_hit(full, config.allow)
    if hit:
        return DietVerdict("allow", f"matches your allow list ({hit})", f"user-allow:{hit}")

    components: list[str] = []

    def set_aside(match: re.Match) -> str:
        components.append(match.group(0).strip())
        return " "

    text = VEG_BROTH.sub(set_aside, PLANT_COMPONENT.sub(set_aside, text))
    full = f"{text}{dept}"

    hit = VEGAN_QUALIFIERS.find(full)
    if hit:
        return DietVerdict("allow", f"explicitly plant-based ({hit})", f"plant-based:{hit}")
    hit = VEGETARIAN_QUALIFIERS.find(full)
    if hit:
        if profile == "vegan":
            return DietVerdict("review", f"vegetarian but not necessarily vegan ({hit})", f"vegetarian-only:{hit}")
        if profile == "lacto-vegetarian":
            egg_free = EGG_FREE.find(full)
            if egg_free:
                return DietVerdict("allow", f"explicitly vegetarian and egg-free ({hit}, {egg_free})",
                                   f"vegetarian-egg-free:{hit}")
            # "Vegetarian"/MorningStar/Quorn products often contain egg: never skip the egg checks.
            verdict = _egg_deny(full)
            if verdict:
                return verdict
            return DietVerdict("review", f"vegetarian but may contain egg ({hit})", f"review:vegetarian:{hit}")
        return DietVerdict("allow", f"explicitly vegetarian ({hit})", f"vegetarian:{hit}")

    match = MEAT_BROTH.search(full)
    if match:
        return DietVerdict("deny", f"meat-based broth/stock ({match.group(0)})", f"meat-broth:{match.group(0)}")
    hit = MEAT_DEPARTMENTS.find(dept)
    if hit:
        return DietVerdict("deny", f"meat/seafood department ({hit})", f"meat-department:{hit}")
    hit = MEAT_KEYWORDS.find(text)
    if hit:
        return DietVerdict("deny", f"contains meat/poultry/seafood ({hit})", f"meat:{hit}")
    for terms, label, rule in (
        (HIDDEN_SEAFOOD, "often made with fish/anchovy", "hidden-seafood"),
        (GELATIN, "usually contains gelatin", "gelatin"),
        (ANIMAL_FAT, "animal fat", "animal-fat"),
    ):
        hit = terms.find(full)
        if hit:
            return DietVerdict("deny", f"{label} ({hit})", f"{rule}:{hit}")

    hit = SAVOURY_PASTRY.find(full)
    if hit:
        return DietVerdict("review", f"savoury pastry that often contains meat ({hit})", f"review:{hit}")

    if profile == "vegan":
        verdict = _vegan_rules(full)
        if verdict:
            return verdict
    else:
        if profile == "lacto-vegetarian" and not EGG_FREE.find(full):
            # Savoury egg products named in the title beat dessert words ("Egg & Cheese Croissant",
            # "Quiche Pastry Bites"); "made with real eggs" in a cake's description does not.
            verdict = _egg_deny(PLANT_COMPONENT.sub(" ", normalize(f"{title} {brand}")))
            if verdict:
                return verdict
        hit = DESSERTS.find(full)
        if hit:
            return DietVerdict("allow", f"sweet baked good/dessert ({hit})", f"dessert:{hit}")
        if profile == "lacto-vegetarian":
            verdict = _egg_rules(full)
            if verdict:
                return verdict

    hit = REVIEW_DISHES.find(CHILI_CONDIMENT.sub(" ", full))  # chili powder/sauce are not chili
    if hit:
        return DietVerdict("review", f"often hides meat, broth, lard or egg ({hit})", f"review:{hit}")
    hit = GENERIC_BROTH.find(full)
    if hit:
        return DietVerdict("review", "broth of unknown origin", f"review:{hit}")

    if profile != "vegan":
        hit = DAIRY.find(full)
        if hit:
            return DietVerdict("allow", f"dairy ({hit})", f"dairy:{hit}")
    if components:
        return DietVerdict("allow", f"plant-based component ({components[0]})", f"plant-component:{components[0]}")
    return DietVerdict("allow", "no animal-derived ingredients detected", None)


def _egg_deny(text: str) -> DietVerdict | None:
    """Egg dishes and shell eggs (``deny``), unless the text says egg-free."""
    if EGG_FREE.find(text):
        return None
    hit = EGG_DISHES.find(text)
    if hit:
        return DietVerdict("deny", f"contains egg ({hit})", f"egg:{hit}")
    hit = SHELL_EGGS.find(text)
    if hit:
        return DietVerdict("deny", f"eggs ({hit})", f"shell-eggs:{hit}")
    return None


def _egg_rules(text: str) -> DietVerdict | None:
    if EGG_FREE.find(text):
        return None
    verdict = _egg_deny(text)
    if verdict:
        return verdict
    hit = BARE_EGG.find(text) or EGG_REVIEW.find(text)
    if hit:
        return DietVerdict("review", f"may contain egg ({hit})", f"review:{hit}")
    return None


def _vegan_rules(text: str) -> DietVerdict | None:
    verdict = _egg_rules(text)
    if verdict:
        return verdict
    plant_stripped = NON_DAIRY_PHRASES.sub(" ", text)
    hit = DAIRY.find(plant_stripped)
    if hit:
        return DietVerdict("deny", f"dairy ({hit})", f"dairy:{hit}")
    hit = VEGAN_EXTRA.find(text)
    if hit:
        return DietVerdict("deny", f"animal-derived ({hit})", f"animal-derived:{hit}")
    hit = DESSERTS.find(text)
    if hit:
        return DietVerdict("review", f"baked goods usually contain egg/dairy ({hit})", f"review:{hit}")
    return None


# ----------------------------------------------------------------- configuration


def _string_list(data: dict, key: str, path: Path) -> tuple[str, ...]:
    value = data.get(key, [])
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{path}: '{key}' must be a list of strings.")
    return tuple(v for v in (s.strip() for s in value) if v)


def load_diet_config(path: str | os.PathLike | None = None, *, profile: str | None = None,
                     include_review: bool | None = None) -> DietConfig:
    """Build a :class:`DietConfig` from ``diet.toml`` plus CLI overrides.

    ``path`` (``--diet-file``) wins over ``KROGER_DIET_FILE``, which wins over
    ``~/.config/kroger-cli/diet.toml``. A missing default file is fine; a
    missing explicitly-named file is an error. ``profile``/``include_review``
    (when not ``None``) override the file.
    """
    explicit = path is not None or bool(os.environ.get("KROGER_DIET_FILE"))
    file = Path(path).expanduser() if path is not None else cfg.diet_config_file()
    data: dict = {}
    source = None
    if file.is_file():
        try:
            with open(file, "rb") as f:
                data = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"Could not read diet file {file}: {exc}") from exc
        source = str(file)
    elif explicit:
        raise ConfigError(f"Diet file not found: {file}")

    file_profile = data.get("profile", DEFAULT_PROFILE)
    file_review = data.get("include_review", False)
    if not isinstance(file_profile, str):
        raise ConfigError(f"{file}: 'profile' must be a string.")
    if not isinstance(file_review, bool):
        raise ConfigError(f"{file}: 'include_review' must be true or false.")
    config = DietConfig(
        profile=file_profile.strip().lower(),
        allow=_string_list(data, "allow", file),
        deny=_string_list(data, "deny", file),
        include_review=file_review,
        source=source,
    )
    overrides = {}
    if profile is not None:
        overrides["profile"] = profile.strip().lower()
    if include_review is not None:
        overrides["include_review"] = include_review
    return replace(config, **overrides) if overrides else config
