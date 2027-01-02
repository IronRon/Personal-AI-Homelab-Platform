from django.test import SimpleTestCase
from apps.assistant.services.food_write_tools import validate_food_write_tool


class FoodWriteToolValidationTests(SimpleTestCase):
    def test_rejects_unknown_write_function(self):
        with self.assertRaises(ValueError):
            validate_food_write_tool("delete_all", {})

    def test_create_food_item_allows_unknown_nutrition_to_remain_null(self):
        preview = validate_food_write_tool("create_food_item", {"name": "Basmati rice", "item_type": "ingredient", "nutrition_basis_unit": "g"})
        self.assertEqual(preview["nutrition"]["calories_per_100"], None)

    def test_create_food_item_rejects_negative_nutrition(self):
        with self.assertRaises(ValueError):
            validate_food_write_tool("create_food_item", {"name": "Rice", "item_type": "ingredient", "nutrition_basis_unit": "g", "calories_per_100": -1})

    def test_recipe_requires_at_least_one_ingredient(self):
        with self.assertRaises(ValueError):
            validate_food_write_tool("create_recipe", {"name": "Chicken curry", "ingredients": []})

from decimal import Decimal
from django.test import TestCase
from apps.food.models import ConsumptionEntry, FoodItem, Recipe, RecipeIngredient, MealPrepBatch
from apps.assistant.services.food_write_tools import (
    FOOD_WRITE_TOOL_NAMES, FoodPreviewConflict, execute_food_write_tool,
    require_reviewed_food_preview,
)


class FoodWriteToolEditDeleteTests(TestCase):
    def setUp(self):
        self.oats = FoodItem.objects.create(
            name="Test Oats", item_type=FoodItem.INGREDIENT,
            nutrition_basis_unit=FoodItem.GRAMS,
        )
        self.rice = FoodItem.objects.create(
            name="Basmati Rice", item_type=FoodItem.INGREDIENT,
            nutrition_basis_unit=FoodItem.GRAMS,
        )

    def test_update_food_item_changes_only_supplied_fields(self):
        result = execute_food_write_tool("update_food_item", {
            "food_item_id": self.oats.pk,
            "name": "Rolled Oats",
            "protein_per_100": "13.2",
        })
        self.oats.refresh_from_db()
        self.assertEqual(result["updated"], "food_item")
        self.assertEqual(self.oats.name, "Rolled Oats")
        self.assertEqual(self.oats.protein_per_100, Decimal("13.2"))
        self.assertIsNone(self.oats.calories_per_100)

    def test_delete_unused_food_item(self):
        result = execute_food_write_tool("delete_food_item", {"food_item_id": self.oats.pk})
        self.assertEqual(result["deleted"], "food_item")
        self.assertFalse(FoodItem.objects.filter(pk=self.oats.pk).exists())

    def test_delete_food_item_is_blocked_when_used_in_recipe(self):
        recipe = Recipe.objects.create(name="Porridge")
        RecipeIngredient.objects.create(recipe=recipe, food_item=self.oats, quantity=Decimal("50"), unit="g")
        with self.assertRaisesMessage(ValueError, "linked to existing records"):
            execute_food_write_tool("delete_food_item", {"food_item_id": self.oats.pk})
        self.assertTrue(FoodItem.objects.filter(pk=self.oats.pk).exists())

    def test_update_recipe_can_replace_ingredient_list(self):
        recipe = Recipe.objects.create(name="Rice bowl")
        RecipeIngredient.objects.create(recipe=recipe, food_item=self.oats, quantity=Decimal("30"), unit="g")
        result = execute_food_write_tool("update_recipe", {
            "recipe_id": recipe.pk,
            "name": "Basmati rice bowl",
            "ingredients": [{"food_item_id": self.rice.pk, "quantity": "100", "unit": "g"}],
        })
        recipe.refresh_from_db()
        self.assertEqual(result["updated"], "recipe")
        self.assertEqual(recipe.name, "Basmati rice bowl")
        self.assertEqual(list(recipe.ingredients.values_list("food_item_id", flat=True)), [self.rice.pk])

    def test_delete_recipe_is_blocked_when_linked_to_meal_prep_batch(self):
        recipe = Recipe.objects.create(name="Meal prep recipe")
        MealPrepBatch.objects.create(name="Four day batch", recipe=recipe, yield_quantity=Decimal("1600"), yield_unit="g")
        with self.assertRaisesMessage(ValueError, "linked to existing meal-prep batches"):
            execute_food_write_tool("delete_recipe", {"recipe_id": recipe.pk})
        self.assertTrue(Recipe.objects.filter(pk=recipe.pk).exists())


def synthetic_write_actions():
    """All supported actions, with every model-supplied persisted field."""
    item = FoodItem.objects.create(name="Synthetic oats", item_type="ingredient", nutrition_basis_unit="g")
    unused = FoodItem.objects.create(name="Unused synthetic", item_type="ingredient", nutrition_basis_unit="g")
    recipe = Recipe.objects.create(name="Synthetic recipe", instructions="Original instructions")
    RecipeIngredient.objects.create(recipe=recipe, food_item=item, quantity="10", unit="g")
    deletable_recipe = Recipe.objects.create(name="Unused recipe")
    batch = execute_food_write_tool("create_meal_prep_batch", {
        "name": "Synthetic batch", "recipe_id": recipe.pk, "yield_quantity": "100", "yield_unit": "g",
    })
    food_fields = {
        "name": " Normalized food ", "item_type": "product", "brand": " Test brand ",
        "nutrition_basis_unit": "ml", "calories_per_100": "12.50",
        "protein_per_100": 2, "carbohydrates_per_100": None, "fat_per_100": "0",
        "nutrition_source": " <script>synthetic source</script> ",
    }
    return [
        ("create_food_item", food_fields),
        ("update_food_item", {"food_item_id": unused.pk, **food_fields}),
        ("delete_food_item", {"food_item_id": unused.pk}),
        ("create_recipe", {"name": " New recipe ", "instructions": " <img src=x onerror=alert(1)>\n" + "Full instructions. " * 100,
                           "ingredients": [{"food_item_id": item.pk, "quantity": "12.500", "unit": "g"}]}),
        ("update_recipe", {"recipe_id": recipe.pk, "name": " Updated recipe ",
                           "instructions": " Replacement instructions ",
                           "ingredients": [{"food_item_id": item.pk, "quantity": "15", "unit": "g"}]}),
        ("delete_recipe", {"recipe_id": deletable_recipe.pk}),
        ("create_meal_prep_batch", {"name": " New batch ", "recipe_id": recipe.pk,
                                  "yield_quantity": "200.000", "yield_unit": "g"}),
        ("log_food_consumption", {"food_item_id": item.pk, "quantity": "1.500", "unit": "g",
                                 "meal_category": ""}),
        ("log_meal_prep_portion", {"batch_id": batch["id"], "quantity": "2.500", "unit": "g",
                                 "meal_category": "snack"}),
    ]


class FoodWritePreviewTests(TestCase):
    def test_every_action_preview_matches_persisted_inputs(self):
        cases = synthetic_write_actions()
        self.assertEqual({name for name, _ in cases}, FOOD_WRITE_TOOL_NAMES)
        for name, args in cases:
            with self.subTest(action=name):
                preview = validate_food_write_tool(name, args)
                self.assertEqual(require_reviewed_food_preview(name, args, preview), preview)
                result = execute_food_write_tool(name, args)
                if name in ("create_food_item", "update_food_item"):
                    item = FoodItem.objects.get(pk=result["id"])
                    values = preview["proposed"] if name == "update_food_item" else {
                        "name": preview["name"], "brand": preview["brand"],
                        "item_type": preview["type"], "nutrition_basis_unit": preview["unit"],
                        "nutrition_source": preview["nutrition_source"], **preview["nutrition"],
                    }
                    self.assertEqual(set(values), set(args) - {"food_item_id"})
                    for field, displayed in values.items():
                        actual = getattr(item, field)
                        self.assertEqual(Decimal(displayed) if isinstance(actual, Decimal) else displayed, actual)
                elif name in ("create_recipe", "update_recipe"):
                    recipe = Recipe.objects.get(pk=result["id"])
                    values = preview["proposed"] if name == "update_recipe" else preview
                    self.assertEqual(values["name"], recipe.name)
                    self.assertEqual(values["instructions"], recipe.instructions)
                    rows = preview.get("proposed_ingredients", preview.get("ingredients"))
                    self.assertEqual([(r["food_item_id"], Decimal(r["quantity"]), r["unit"]) for r in rows],
                                     list(recipe.ingredients.values_list("food_item_id", "quantity", "unit")))
                elif name == "create_meal_prep_batch":
                    batch = MealPrepBatch.objects.get(pk=result["id"])
                    for field in ("name", "recipe_id", "yield_unit"):
                        self.assertEqual(preview[field], getattr(batch, field))
                    self.assertEqual(Decimal(preview["yield_quantity"]), batch.yield_quantity)
                    self.assertEqual([(r["food_item_id"], Decimal(r["quantity"]), r["unit"], r["price_observation_id"])
                                      for r in preview["ingredients"]],
                                     list(batch.ingredients.values_list("food_item_id", "quantity", "unit", "price_observation_id")))
                elif name.startswith("log_"):
                    entry = ConsumptionEntry.objects.get(pk=result["id"])
                    self.assertEqual(Decimal(preview["quantity"]), entry.quantity)
                    self.assertEqual(preview["unit"], entry.unit)
                    self.assertEqual(preview["meal_category"], entry.meal_category)
                    self.assertEqual(preview.get("food_item_id"), entry.food_item_id)
                    self.assertEqual(preview.get("batch_id"), entry.meal_prep_batch_id)
                else:
                    model = FoodItem if name == "delete_food_item" else Recipe
                    self.assertFalse(model.objects.filter(pk=result["id"]).exists())

    def test_omitting_any_preview_field_fails_closed_for_every_action(self):
        import copy
        def paths(value, prefix=()):
            if isinstance(value, dict):
                for key, child in value.items():
                    yield prefix + (key,)
                    yield from paths(child, prefix + (key,))
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    yield from paths(child, prefix + (index,))

        for name, args in synthetic_write_actions():
            preview = validate_food_write_tool(name, args)
            for field in paths(preview):
                with self.subTest(action=name, field=field):
                    incomplete = copy.deepcopy(preview)
                    container = incomplete
                    for key in field[:-1]:
                        container = container[key]
                    del container[field[-1]]
                    with self.assertRaises(FoodPreviewConflict):
                        require_reviewed_food_preview(name, args, incomplete)
            with self.subTest(action=name, field="missing_preview"):
                with self.assertRaises(FoodPreviewConflict):
                    require_reviewed_food_preview(name, args, None)

    def test_malformed_reviewed_preview_fails_closed(self):
        args = {"name": "Synthetic", "item_type": "ingredient", "nutrition_basis_unit": "g"}
        preview = validate_food_write_tool("create_food_item", args)
        for invalid in (float("nan"), object(), True):
            with self.subTest(value=type(invalid).__name__):
                with self.assertRaises(FoodPreviewConflict):
                    require_reviewed_food_preview("create_food_item", args, {**preview, "extra": invalid})

    def test_changed_arguments_and_current_recipe_content_are_not_substituted(self):
        cases = dict(synthetic_write_actions())
        args = cases["create_food_item"]
        preview = validate_food_write_tool("create_food_item", args)
        with self.assertRaises(FoodPreviewConflict):
            require_reviewed_food_preview("create_food_item", {**args, "nutrition_source": "Different"}, preview)
        args = cases["update_recipe"]
        preview = validate_food_write_tool("update_recipe", args)
        Recipe.objects.filter(pk=args["recipe_id"]).update(instructions="Changed by manual UI")
        with self.assertRaises(FoodPreviewConflict):
            require_reviewed_food_preview("update_recipe", args, preview)
        preview = validate_food_write_tool("update_recipe", args)
        RecipeIngredient.objects.filter(recipe_id=args["recipe_id"]).update(quantity="20")
        with self.assertRaises(FoodPreviewConflict):
            require_reviewed_food_preview("update_recipe", args, preview)
        args = cases["log_meal_prep_portion"]
        preview = validate_food_write_tool("log_meal_prep_portion", args)
        execute_food_write_tool("log_meal_prep_portion", args)
        with self.assertRaises(FoodPreviewConflict):
            require_reviewed_food_preview("log_meal_prep_portion", args, preview)
