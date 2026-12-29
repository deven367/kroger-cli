import pytest

from kroger_cli import config as cfg
from kroger_cli.diet import DietConfig, classify_item, load_diet_config
from kroger_cli.errors import ConfigError

LACTO = DietConfig()


def status(title, description="", brand="", categories=(), departments=(), config=LACTO):
    return classify_item(title, description, brand, categories, departments, config=config).status


# --------------------------------------------------------- lacto-vegetarian


@pytest.mark.parametrize("title", [
    "Boneless Skinless Chicken Breast", "Ground Beef 80/20", "Butterball Turkey", "Pork Chops", "Thick Cut Bacon",
    "Spiral Ham", "Italian Sausage", "Pepperoni Pizza", "Genoa Salami", "Ribeye Steak", "Lamb Chops", "Veal Cutlets",
    "Venison Jerky", "Frozen Shrimp", "Atlantic Salmon", "Chunk Light Tuna", "Snow Crab Legs", "Lobster Tails",
    "Fish Sticks", "Seafood Medley", "Beef Jerky", "Buffalo Wings", "Baby Back Ribs", "Smoked Brisket",
    "Prosciutto", "Mexican Chorizo", "Hot Dogs", "Bratwurst", "Frozen Meatballs", "Deli Meat Variety Pack",
    "Oscar Mayer Lunchables", "Tyson Any Variety", "Sardines in Olive Oil",
])
def test_lacto_denies_meat_and_seafood(title):
    assert status(title) == "deny"


@pytest.mark.parametrize("title,rule", [
    ("Swanson Chicken Broth", "meat-broth"),
    ("Kitchen Basics Beef Stock", "meat-broth"),
    ("Kettle & Fire Bone Broth", "meat-broth"),
    ("Knox Unflavored Gelatin", "gelatin"),
    ("Jell-O Strawberry", "gelatin"),
    ("Jello Cups", "gelatin"),
    ("Jet-Puffed Marshmallows", "gelatin"),
    ("Haribo Gummy Bears", "gelatin"),
    ("Vitamin Gummies", "gelatin"),
    ("Armour Lard", "animal-fat"),
    ("Beef Tallow", "meat"),
    ("Atora Suet", "animal-fat"),
    ("Hellmann's Real Mayonnaise", "egg"),
    ("Kraft Mayo", "egg"),
    ("Garlic Aioli", "egg"),
    ("Kluski Egg Noodles", "egg"),
    ("Fresh Egg Pasta", "egg"),
    ("Frozen Omelet", "egg"),
    ("Spinach Quiche", "egg"),
    ("Veggie Frittata", "egg"),
    ("Deviled Egg Kit", "egg"),
    ("Egg Salad Sandwich", "egg"),
    ("Starbucks Egg Bites", "egg"),
    ("Kroger Large Eggs", "shell-eggs"),
    ("Grade A Dozen Eggs", "shell-eggs"),
    ("Eggland's Best Eggs", "shell-eggs"),
    ("Lea & Perrins Worcestershire Sauce", "hidden-seafood"),
    ("Ken's Caesar Dressing", "hidden-seafood"),
    ("Red Boat Fish Sauce", "meat"),
    ("Lee Kum Kee Oyster Sauce", "meat"),
    ("Anchovy Paste", "hidden-seafood"),
    ("Bonito Flakes", "hidden-seafood"),
    ("Instant Dashi", "hidden-seafood"),
])
def test_lacto_denies_hidden_animal_ingredients(title, rule):
    verdict = classify_item(title, config=LACTO)
    assert verdict.status == "deny", verdict
    assert verdict.matched_rule.startswith(rule), verdict


@pytest.mark.parametrize("title", [
    "Beyond Meat Beyond Burger", "Impossible Burger", "Plant-Based Chicken Nuggets", "Plant-Based Sausage",
    "Vegan Mayo", "Gardein Ultimate Beefless Burger", "Tofurky Deli Slices", "Vegan Chili", "Eggless Cookie Dough",
    "Plant Based Caesar Dressing", "Egg-Free Veggie Sausage Links", "Eggless Vegetarian Lasagna",
])
def test_lacto_allows_explicit_plant_based(title):
    assert status(title) == "allow"


GENERIC_VEGETARIAN = [
    "Morningstar Farms Grillers", "MorningStar Farms Veggie Breakfast Sausage Patties", "Quorn Meatless Nuggets",
    "Quorn Chik'n Cutlets", "Veggie Burger Patties", "Veggie Sausage Links", "Veggie Bacon Strips",
    "Meatless Crumbles", "Vegetarian Refried Beans", "Vegetarian Lasagna",
]


@pytest.mark.parametrize("title", GENERIC_VEGETARIAN)
def test_lacto_reviews_generic_vegetarian_that_may_contain_egg(title):
    verdict = classify_item(title, config=LACTO)
    assert verdict.status == "review", verdict
    assert status(title, config=DietConfig(profile="vegetarian")) == "allow"


@pytest.mark.parametrize("title", [
    "Vegetarian Egg Noodle Lasagna", "Vegetarian Egg Pasta Bake", "Meatless Mayo Pasta Salad",
    "MorningStar Farms Veggie Egg & Cheese Breakfast Sandwich",
])
def test_lacto_generic_vegetarian_still_runs_egg_checks(title):
    verdict = classify_item(title, config=LACTO)
    assert verdict.status == "deny" and verdict.matched_rule.startswith("egg"), verdict
    assert status(title, config=DietConfig(profile="vegetarian")) == "allow"


@pytest.mark.parametrize("title", [
    "Kroger 2% Milk", "Tillamook Cheese", "Chobani Greek Yogurt", "Kerrygold Butter", "Ghee", "Heavy Cream",
    "Paneer", "Queso Fresco", "Ben & Jerry's Ice Cream", "Daisy Sour Cream",
])
def test_lacto_allows_dairy(title):
    verdict = classify_item(title, config=LACTO)
    assert verdict.status == "allow" and verdict.matched_rule.startswith("dairy"), verdict


@pytest.mark.parametrize("title", [
    "Chocolate Cake", "Chips Ahoy Cookies", "Fudge Brownie Mix", "Vanilla Cupcakes", "Blueberry Muffins",
    "Puff Pastry", "Glazed Donuts", "Apple Pie", "Tiramisu", "Egg Custard", "New York Cheesecake",
    "Eggo Waffles", "Buttermilk Pancake Mix", "Cinnamon Rolls", "Brioche Buns",
])
def test_lacto_allows_sweet_baked_goods_even_with_egg(title):
    verdict = classify_item(title, "made with real eggs", config=LACTO)
    assert verdict.status == "allow" and verdict.matched_rule.startswith("dessert"), verdict


@pytest.mark.parametrize("title", [
    "Egg & Cheese Croissant Sandwiches", "Egg & Cheese English Muffin Breakfast Sandwich",
    "Belgian Waffle Egg and Cheese", "Spinach Quiche Pastry Bites",
])
def test_lacto_savoury_egg_dishes_beat_dessert_words(title):
    verdict = classify_item(title, config=LACTO)
    assert verdict.status == "deny" and verdict.matched_rule.startswith("egg"), verdict


@pytest.mark.parametrize("title", [
    "Chocolate Cake", "Vanilla Ice Cream", "Chocolate Chip Cookies", "Tiramisu", "Custard",
])
def test_lacto_genuine_desserts_still_allowed(title):
    assert status(title) == "allow"


@pytest.mark.parametrize("title", [
    "Hearty Chili", "Maruchan Ramen", "Beef-free Pho Kit", "Old El Paso Refried Beans", "French Onion Soup",
    "Chicken-less Tortilla Soup", "Pad Thai Kit", "Frozen Fried Rice", "Progresso Soup", "Tomato Soup",
])
def test_lacto_reviews_dishes_that_hide_meat(title):
    # "Beef-free"/"Chicken-less" still mention meat words -> deny is acceptable; plain names must be review.
    verdict = classify_item(title, config=LACTO)
    assert verdict.status in ("review", "deny"), verdict
    if not any(w in title.lower() for w in ("beef", "chicken")):
        assert verdict.status == "review", verdict


def test_vegetable_broth_allowed_but_meat_broth_denied():
    assert status("Pacific Vegetable Broth") == "allow"
    assert status("Imagine Veggie Stock") == "allow"
    assert status("Mushroom Broth") == "allow"
    assert status("Organic Chicken Stock") == "deny"
    assert status("Broth Concentrate") == "review"


def test_condiments_are_not_chili_dishes():
    assert status("McCormick Chili Powder") == "allow"
    assert status("Sweet Chili Sauce") == "allow"
    assert status("Wolf Brand Chili") == "review"


def test_word_boundaries_avoid_false_positives():
    for title in ("Eggplant Parmesan", "Graham Crackers", "Hamburger Buns", "Chickpeas", "Goldfish Crackers",
                  "Butternut Squash", "Promo codes inside: Cheerios", "Shampoo"):
        assert status(title) == "allow", title


def test_department_and_brand_signals():
    assert status("Family Pack", categories=["Meat & Seafood"]) == "deny"
    assert status("Party Tray", departments=["Poultry"]) == "deny"
    assert status("Any variety", brand="Johnsonville") == "deny"
    assert status("Save $1", "on Oscar Mayer Deli Fresh") == "deny"


# --------------------------------------------------------- other profiles


def test_vegetarian_allows_eggs_and_mayo():
    veg = DietConfig(profile="vegetarian")
    assert status("Kroger Large Eggs", config=veg) == "allow"
    assert status("Dozen Eggs", config=veg) == "allow"
    assert status("Eggland's Best", config=veg) == "allow"
    assert status("Hellmann's Mayo", config=veg) == "allow"
    assert status("Chicken Breast", config=veg) == "deny"
    assert status("Jell-O", config=veg) == "deny"


def test_vegan_denies_dairy_and_eggs_but_allows_plant_milks():
    vegan = DietConfig(profile="vegan")
    assert status("Greek Yogurt", config=vegan) == "deny"
    assert status("Large Eggs", config=vegan) == "deny"
    assert status("Clover Honey", config=vegan) == "deny"
    assert status("Silk Almond Milk", config=vegan) == "allow"
    assert status("Jif Peanut Butter", config=vegan) == "allow"
    assert status("Vegan Cheese Shreds", config=vegan) == "allow"
    assert status("Morningstar Farms Grillers", config=vegan) == "review"
    assert status("Chocolate Cake", config=vegan) == "review"


def test_none_profile_allows_everything_except_user_deny():
    none = DietConfig(profile="none", deny=("spinach",))
    assert status("Beef Brisket", config=none) == "allow"
    assert status("Baby Spinach", config=none) == "deny"


def test_unknown_profile_rejected():
    with pytest.raises(ConfigError, match="Unknown diet profile"):
        DietConfig(profile="pescatarian")


# --------------------------------------------------------- user overrides


def test_user_allow_beats_builtin_rules_and_deny_beats_allow():
    config = DietConfig(allow=("Turkey Hill", "large eggs"), deny=("eggs",))
    allowed = classify_item("Turkey Hill Ice Cream", config=config)
    assert allowed.status == "allow" and allowed.matched_rule == "user-allow:Turkey Hill"
    denied = classify_item("Kroger Large Eggs", config=config)
    assert denied.status == "deny" and denied.matched_rule == "user-deny:eggs"


def test_user_allow_beats_review():
    config = DietConfig(allow=("Amy's",))
    assert status("Amy's Lentil Soup", config=config) == "allow"
    assert status("Amy's Lentil Soup") == "review"


def test_user_rules_match_whole_words_only():
    config = DietConfig(deny=("ham",))
    assert status("Graham Crackers", config=config) == "allow"
    assert status("Hamburger Buns", config=config) == "allow"
    verdict = classify_item("Honey Ham Slices", config=DietConfig(profile="none", deny=("ham",)))
    assert verdict.status == "deny" and verdict.matched_rule == "user-deny:ham"
    allowed = classify_item("Turkey Hill Vanilla Bean", config=DietConfig(allow=("Turkey Hill",)))
    assert allowed.status == "allow" and allowed.matched_rule == "user-allow:Turkey Hill"
    assert status("Turkey Hill Vanilla Bean") == "deny"  # the built-in "turkey" keyword without the allow rule
    assert status("Kroger Large Eggs", config=DietConfig(profile="vegetarian", deny=("egg",))) == "deny"


def test_user_deny_matches_brand_and_categories():
    config = DietConfig(deny=("Nestle",))
    assert status("Chocolate Chips", brand="Nestle", config=config) == "deny"


# --------------------------------------------------------- diet.toml loading


def test_default_config_without_file():
    config = load_diet_config()
    assert config == DietConfig()
    assert config.source is None


def test_diet_toml_is_loaded_from_config_dir():
    path = cfg.diet_config_file()
    cfg.ensure_private_dir(path.parent)
    path.write_text('profile = "vegetarian"\nallow = ["Turkey Hill"]\ndeny = ["Nestle", " "]\n'
                    "include_review = true\n")
    config = load_diet_config()
    assert config.profile == "vegetarian" and config.allow == ("Turkey Hill",) and config.deny == ("Nestle",)
    assert config.include_review is True and config.source == str(path)


def test_env_override_and_flag_precedence(tmp_path, monkeypatch):
    env_file = tmp_path / "env-diet.toml"
    env_file.write_text('profile = "vegan"\n')
    monkeypatch.setenv("KROGER_DIET_FILE", str(env_file))
    assert cfg.diet_config_file() == env_file
    assert load_diet_config().profile == "vegan"

    flag_file = tmp_path / "flag-diet.toml"
    flag_file.write_text('profile = "none"\ninclude_review = true\n')
    assert load_diet_config(flag_file).profile == "none"
    config = load_diet_config(flag_file, profile="Lacto-Vegetarian", include_review=False)
    assert config.profile == "lacto-vegetarian" and config.include_review is False


def test_missing_explicit_file_is_error(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="not found"):
        load_diet_config(tmp_path / "nope.toml")
    monkeypatch.setenv("KROGER_DIET_FILE", str(tmp_path / "nope.toml"))
    with pytest.raises(ConfigError, match="not found"):
        load_diet_config()


@pytest.mark.parametrize("content,match", [
    ("profile = [", "Could not read"),
    ("profile = 3", "'profile' must be a string"),
    ('profile = "keto"', "Unknown diet profile"),
    ("allow = [1, 2]", "'allow' must be a list"),
    ('include_review = "yes"', "include_review"),
])
def test_invalid_diet_toml(tmp_path, content, match):
    path = tmp_path / "diet.toml"
    path.write_text(content)
    with pytest.raises(ConfigError, match=match):
        load_diet_config(path)


def test_egg_beaters_denied_while_just_egg_allowed():
    for profile in ("lacto-vegetarian", "vegan"):
        config = DietConfig(profile=profile)
        verdict = classify_item("Egg Beaters Original Liquid Egg Substitute", config=config)
        assert verdict.status == "deny", (profile, verdict)
        just_egg = classify_item("JUST Egg Folded Plant-Based", config=config)
        assert just_egg.status == "allow", (profile, just_egg)



@pytest.mark.parametrize("title, profile, expected", [
    ("Chicken Sandwich with Vegan Mayo", "lacto-vegetarian", "deny"),
    ("Tuna Salad made with Plant-Based Mayo", "vegan", "deny"),
    ("Vegetable Broth with Egg Noodles", "lacto-vegetarian", "deny"),
    ("Vegetable Broth with Egg Noodles", "vegan", "deny"),
    ("Beef & Vegetable Broth Soup", "vegetarian", "deny"),
    # Legitimate plant-based substitutes stay allowed.
    ("Vegan Mayo", "lacto-vegetarian", "allow"),
    ("Vegan Mayo", "vegan", "allow"),
    ("Plant-Based Chicken Nuggets with Vegan Ranch", "vegan", "allow"),
    ("Beyond Burger with Vegan Cheese", "vegan", "allow"),
    ("Pacific Vegetable Broth", "vegan", "allow"),
    ("Vegetable Broth Noodle Cups", "lacto-vegetarian", "allow"),
])
def test_plant_qualifiers_apply_only_to_their_component(title, profile, expected):
    assert status(title, config=DietConfig(profile=profile)) == expected
