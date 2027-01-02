"""Owner-only Food API. Existing forms and services remain the domain authority.

Mutations require an Idempotency-Key of 1–128 ASCII letters, digits or ._~-.
Retry with the same key and identical method, path, query, content type,
conditional headers and body. A different request with the same key conflicts;
successful records have no automatic expiry. The calculation POST is read-only.
Batch consumption checks each entry against the full yield, not cumulative use.
PATCH additionally requires the expected_version from GET ?edit_state=1.
These state tokens are not revision counters and do not fence stale desktop writes.
Filtered lists use descending ID cursors: repeat the same q/date on every page.
"""
import json
import math
import re
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, time, timezone as datetime_timezone
from decimal import Decimal
from functools import wraps

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.forms.models import model_to_dict
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from apps.core.api.idempotency import MAX_BODY_BYTES, idempotent_db_write
from apps.core.api.permissions import IsOwner
from apps.food import forms, models
from apps.food.services import calculations, consumption as consumption_service, cost_history as history_service
from apps.food.services import meal_prep, purchases as purchase_service


class StaleEditState(Exception):
    pass


def endpoint(methods, *, idempotent=True):
    def decorate(fn):
        @wraps(fn)
        def guarded(request, *args, **kwargs):
            def operation():
                try:
                    return fn(request, *args, **kwargs)
                except StaleEditState:
                    return Response({"error": {"code": "stale_version",
                                               "message": "The resource has changed.",
                                               "fields": {}}}, status=409)
                except DjangoValidationError as exc:
                    raise ValidationError(getattr(exc, "message_dict", {"non_field_errors": exc.messages}))
                except ValueError as exc:
                    raise ValidationError({"non_field_errors": [str(exc)]})
                except Http404:
                    raise NotFound()
            # IsOwner and session CSRF run in DRF before this point. Food records
            # share that single owner; target lookups occur inside the callback.
            if idempotent and request.method in ("POST", "PATCH", "DELETE"):
                return idempotent_db_write(request, operation)
            return operation()
        return never_cache(api_view(methods)(
            authentication_classes([SessionAuthentication])(
                permission_classes([IsOwner])(guarded))))
    return decorate


def payload(request, fields):
    data = request.data
    if not isinstance(data, dict) or set(data) - set(fields):
        raise ValidationError({"non_field_errors": ["Expected an object with only supported fields."]})
    if any(isinstance(v, (dict, list, bool)) for v in data.values()):
        raise ValidationError({"non_field_errors": ["Expected scalar field values."]})
    return data


def confirmed_payload(request, fields):
    data = request.data
    if not isinstance(data, dict) or set(data) - set(fields) - {"confirm", "expected_version"}:
        raise ValidationError({"non_field_errors": ["Expected an object with only supported fields."]})
    if data.get("confirm") is not True:
        raise ValidationError({"confirm": ["Explicit confirmation is required."]})
    if any(isinstance(v, (dict, list, bool)) for key, v in data.items() if key != "confirm"):
        raise ValidationError({"non_field_errors": ["Expected scalar field values."]})
    return dict(data)


def valid(form):
    if not form.is_valid():
        raise ValidationError({k: list(v) for k, v in form.errors.items()})
    return form.cleaned_data


def json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [json_value(item) for item in value]
    return value


def row(obj, fields):
    return {key: json_value(getattr(obj, key)) for key in fields}


ITEM = ("id", "name", "item_type", "brand", "nutrition_basis_unit", "calories_per_100",
        "protein_per_100", "carbohydrates_per_100", "fat_per_100", "nutrition_source", "created_at", "updated_at")
PRICE = ("id", "food_item_id", "package_quantity", "package_unit", "paid_price",
         "reference_price", "currency", "observed_at", "source")
RECIPE = ("id", "name", "instructions", "created_at", "updated_at")
INGREDIENT = ("id", "recipe_id", "food_item_id", "quantity", "unit", "price_observation_id")
BATCH = ("id", "name", "recipe_id", "cooked_at", "yield_quantity", "yield_unit", "created_at", "updated_at")
BATCH_INGREDIENT = ("id", "batch_id", "food_item_id", "food_item_name_snapshot", "price_observation_id",
                    "quantity", "unit", "calories", "protein", "carbohydrates", "fat", "estimated_cost",
                    "currency", "nutrition_source", "cost_source")
ENTRY = ("id", "food_item_id", "meal_prep_batch_id", "price_observation_id", "is_quick_add", "source_name",
         "quantity", "unit", "consumed_at", "meal_category", "calories", "protein", "carbohydrates", "fat",
         "estimated_cost", "currency", "nutrition_source", "cost_source", "created_at", "updated_at")
PURCHASE = ("id", "description", "food_item_id", "purchased_at", "amount_paid", "currency",
            "quantity", "unit", "source", "created_at")


def page(request, qs, fields):
    cursor = request.query_params.get("before")
    if cursor is not None:
        if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 18 or int(cursor) < 1:
            raise ValidationError({"before": ["Invalid cursor."]})
        qs = qs.filter(pk__lt=int(cursor))
    rows = list(qs.order_by("-pk")[:51])
    return Response({"data": [row(obj, fields) for obj in rows[:50]],
                     "next": str(rows[49].pk) if len(rows) > 50 else None})


def form_create(request, form_class, fields, *args, **kwargs):
    data = payload(request, fields)
    form = form_class(*args, data=data, **kwargs)
    valid(form)
    obj = form.save()
    return obj


def canonical_value(value):
    """Encode editable model state independently of JSON and database adapters."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite editable value")
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite editable value")
        return value
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            value = value.astimezone(datetime_timezone.utc)
        return value.isoformat(timespec="microseconds")
    if isinstance(value, time):
        return value.isoformat(timespec="microseconds")
    if isinstance(value, date):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise TypeError("Unsupported editable field type")


def edit_state(obj, fields):
    editable = model_to_dict(obj, fields=fields)
    parents = {}
    if isinstance(obj, models.PriceObservation):
        parents["food_item_id"] = obj.food_item_id
    elif isinstance(obj, models.RecipeIngredient):
        parents["recipe_id"] = obj.recipe_id
    canonical = {
        "model": obj._meta.label_lower,
        "id": obj.pk,
        "parents": parents,
        "fields": {key: canonical_value(value) for key, value in editable.items()},
    }
    if isinstance(obj, models.ConsumptionEntry):
        # Snapshot/source state participates even for metadata-only edits and deletion.
        canonical["consumption_state"] = {
            key: canonical_value(getattr(obj, key)) for key in ENTRY if key != "id"
        }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    token = salted_hmac("food.api.edit-state.v1", encoded, algorithm="sha256").hexdigest()
    result = {"id": obj.pk, **parents, **canonical["fields"], "edit_token": token}
    if isinstance(obj, models.ConsumptionEntry) and obj.is_quick_add:
        # Keep the same token inputs used by PATCH and DELETE while exposing
        # the complete Quick Add state, including read-only provenance.
        result = {**canonical["consumption_state"], **result}
    if len(JSONRenderer().render({"data": result})) > MAX_BODY_BYTES:
        raise ValidationError({"non_field_errors": ["Edit state is too large."]})
    return result


def edit_datetime(value, field):
    """Keep legacy minute input and accept precise, explicitly aware ISO input."""
    if not isinstance(value, str):
        raise ValidationError({field: ["Enter a valid date and time."]})
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}", value):
        # The existing desktop form validates these local minute-only values.
        return value
    pattern = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
               r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
    if re.fullmatch(pattern, value):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            if timezone.is_aware(parsed):
                return parsed
    raise ValidationError({field: ["Enter a valid date and time with a timezone."]})


def check_version(obj, fields, expected):
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValidationError({"expected_version": ["A valid edit token is required."]})
    if not constant_time_compare(expected, edit_state(obj, fields)["edit_token"]):
        raise StaleEditState()


def form_update(request, obj, form_class, fields, *args):
    changes = dict(payload(request, (*fields, "expected_version")))
    expected = changes.pop("expected_version", None)
    if not changes:
        raise ValidationError({"non_field_errors": ["Provide at least one field."]})
    check_version(obj, fields, expected)
    if form_class is forms.PriceObservationForm and "observed_at" in changes:
        changes["observed_at"] = edit_datetime(changes["observed_at"], "observed_at")
    data = model_to_dict(obj, fields=fields)
    data.update(changes)
    form = form_class(*args, data=data, instance=obj)
    valid(form)
    updated = form.save(commit=False)
    updated.full_clean()
    updated.save()
    # Reload database-normalized decimals and timestamps before issuing a token.
    updated.refresh_from_db()
    return updated


@endpoint(["GET", "POST"])
def items(request):
    if request.method == "GET":
        if len(request.query_params.getlist("q")) > 1:
            raise ValidationError({"q": ["Provide one search query."]})
        query = request.query_params.get("q", "").strip()
        if len(query) > 200:
            raise ValidationError({"q": ["Search query is too long."]})
        qs = models.FoodItem.objects.all()
        if query:
            qs = qs.filter(Q(name__icontains=query) | Q(brand__icontains=query))
        return page(request, qs, ITEM)
    obj = form_create(request, forms.FoodItemForm, forms.FoodItemForm.Meta.fields)
    return Response({"data": row(obj, ITEM)}, status=201)


@endpoint(["GET", "PATCH"])
def item(request, pk):
    queryset = models.FoodItem.objects
    if request.method == "PATCH":
        queryset = queryset.select_for_update()
    obj = get_object_or_404(queryset, pk=pk)
    if request.method == "PATCH":
        obj = form_update(request, obj, forms.FoodItemForm, forms.FoodItemForm.Meta.fields)
        return Response({"data": {**row(obj, ITEM), "edit_token": edit_state(obj, forms.FoodItemForm.Meta.fields)["edit_token"]}})
    if request.query_params.get("edit_state") == "1":
        return Response({"data": edit_state(obj, forms.FoodItemForm.Meta.fields)})
    return Response({"data": row(obj, ITEM)})


@endpoint(["GET", "POST"])
def prices(request, pk):
    queryset = models.FoodItem.objects
    if request.method == "POST":
        queryset = queryset.select_for_update()
    food = get_object_or_404(queryset, pk=pk)
    if request.method == "GET":
        return page(request, food.price_observations.all(), PRICE)
    obj = form_create(request, forms.PriceObservationForm, forms.PriceObservationForm.Meta.fields, food)
    return Response({"data": row(obj, PRICE)}, status=201)


@endpoint(["GET", "PATCH"])
def price(request, pk, price_pk):
    foods = models.FoodItem.objects
    if request.method == "PATCH":
        foods = foods.select_for_update()
    food = get_object_or_404(foods, pk=pk)
    observations = food.price_observations
    if request.method == "PATCH":
        observations = observations.select_for_update()
    obj = get_object_or_404(observations, pk=price_pk)
    if request.method == "PATCH":
        obj = form_update(request, obj, forms.PriceObservationForm, forms.PriceObservationForm.Meta.fields, food)
        return Response({"data": {**row(obj, PRICE), "edit_token": edit_state(obj, forms.PriceObservationForm.Meta.fields)["edit_token"]}})
    if request.query_params.get("edit_state") == "1":
        return Response({"data": edit_state(obj, forms.PriceObservationForm.Meta.fields)})
    return Response({"data": row(obj, PRICE)})


@endpoint(["POST"], idempotent=False)
def calculate(request, pk):
    food = get_object_or_404(models.FoodItem, pk=pk)
    data = payload(request, ("quantity", "unit", "price_observation"))
    form = forms.BatchIngredientForm(data={**data, "food_item": food.pk})
    cleaned = valid(form)
    nutrition, cost = calculations.calculate_consumption(
        food, cleaned["quantity"], cleaned["unit"], cleaned["price_observation"])
    return Response({"data": {"nutrition": json_value(nutrition), "estimated_cost": json_value(cost),
                              "currency": cleaned["price_observation"].currency if cost is not None else None}})


@endpoint(["GET", "POST"])
def recipes(request):
    if request.method == "GET":
        return page(request, models.Recipe.objects.all(), RECIPE)
    obj = form_create(request, forms.RecipeForm, forms.RecipeForm.Meta.fields)
    return Response({"data": row(obj, RECIPE)}, status=201)


@endpoint(["GET", "PATCH"])
def recipe(request, pk):
    queryset = models.Recipe.objects
    if request.method == "PATCH":
        queryset = queryset.select_for_update()
    obj = get_object_or_404(queryset, pk=pk)
    if request.method == "PATCH":
        obj = form_update(request, obj, forms.RecipeForm, forms.RecipeForm.Meta.fields)
        return Response({"data": {**row(obj, RECIPE), "edit_token": edit_state(obj, forms.RecipeForm.Meta.fields)["edit_token"]}})
    if request.query_params.get("edit_state") == "1":
        return Response({"data": edit_state(obj, forms.RecipeForm.Meta.fields)})
    estimate = calculations.calculate_recipe_estimate(obj)
    return Response({"data": {**row(obj, RECIPE), "estimate": json_value(estimate)}})


@endpoint(["GET", "POST"])
def recipe_ingredients(request, pk):
    queryset = models.Recipe.objects
    if request.method == "POST":
        queryset = queryset.select_for_update()
    parent = get_object_or_404(queryset, pk=pk)
    if request.method == "GET":
        return page(request, parent.ingredients.all(), INGREDIENT)
    data = payload(request, forms.RecipeIngredientForm.Meta.fields)
    form = forms.RecipeIngredientForm(data=data)
    valid(form)
    obj = form.save(commit=False)
    obj.recipe = parent
    obj.full_clean()
    obj.save()
    return Response({"data": row(obj, INGREDIENT)}, status=201)


@endpoint(["GET", "PATCH", "DELETE"])
def recipe_ingredient(request, pk, ingredient_pk):
    recipes = models.Recipe.objects
    if request.method in ("PATCH", "DELETE"):
        recipes = recipes.select_for_update()
    parent = get_object_or_404(recipes, pk=pk)
    ingredients = parent.ingredients
    if request.method in ("PATCH", "DELETE"):
        ingredients = ingredients.select_for_update()
    obj = get_object_or_404(ingredients, pk=ingredient_pk)
    if request.method == "DELETE":
        data = confirmed_payload(request, ())
        check_version(obj, forms.RecipeIngredientForm.Meta.fields, data.get("expected_version"))
        obj.delete()
        return Response({"data": {"id": ingredient_pk, "deleted": True}})
    if request.method == "PATCH":
        obj = form_update(request, obj, forms.RecipeIngredientForm, forms.RecipeIngredientForm.Meta.fields)
        return Response({"data": {**row(obj, INGREDIENT), "edit_token": edit_state(obj, forms.RecipeIngredientForm.Meta.fields)["edit_token"]}})
    if request.query_params.get("edit_state") == "1":
        return Response({"data": edit_state(obj, forms.RecipeIngredientForm.Meta.fields)})
    return Response({"data": row(obj, INGREDIENT)})


@endpoint(["GET", "POST"])
def batches(request):
    if request.method == "GET":
        return page(request, models.MealPrepBatch.objects.all(), BATCH)
    raw = request.data
    if not isinstance(raw, dict) or set(raw) - (set(forms.MealPrepBatchForm.Meta.fields) | {"ingredients"}):
        raise ValidationError({"non_field_errors": ["Invalid batch fields."]})
    ingredients = raw.get("ingredients")
    if not isinstance(ingredients, list) or not 1 <= len(ingredients) <= 100:
        raise ValidationError({"ingredients": ["Provide between 1 and 100 ingredients."]})
    data = {k: v for k, v in raw.items() if k != "ingredients"}
    if any(isinstance(v, (dict, list, bool)) for v in data.values()):
        raise ValidationError({"non_field_errors": ["Expected scalar batch fields."]})
    batch_form = forms.MealPrepBatchForm(data=data)
    cleaned = valid(batch_form)
    inputs = []
    for ingredient in ingredients:
        if (not isinstance(ingredient, dict)
                or set(ingredient) - {"food_item", "quantity", "unit", "price_observation"}
                or any(isinstance(v, (dict, list, bool)) for v in ingredient.values())):
            raise ValidationError({"ingredients": ["Invalid ingredient fields."]})
        data = valid(forms.BatchIngredientForm(data=ingredient))
        if not data.get("food_item"):
            raise ValidationError({"ingredients": ["Each ingredient requires a food item."]})
        inputs.append(meal_prep.BatchIngredientInput(
            food_item=data["food_item"], quantity=data["quantity"], unit=data["unit"],
            price_observation=data["price_observation"]))
    obj = meal_prep.create_meal_prep_batch(**cleaned, ingredients=inputs)
    return Response({"data": row(obj, BATCH)}, status=201)


@endpoint(["GET"])
def batch(request, pk):
    obj = get_object_or_404(models.MealPrepBatch, pk=pk)
    return Response({"data": {**row(obj, BATCH), "totals": json_value(calculations.calculate_batch_totals(obj))}})


@endpoint(["GET"])
def batch_ingredients(request, pk):
    parent = get_object_or_404(models.MealPrepBatch, pk=pk)
    return page(request, parent.ingredients.all(), BATCH_INGREDIENT)


@endpoint(["POST"])
def batch_consumption(request, pk):
    obj = get_object_or_404(models.MealPrepBatch.objects.select_for_update(), pk=pk)
    data = payload(request, ("quantity", "unit", "consumed_at", "meal_category"))
    cleaned = valid(forms.BatchConsumptionForm(obj, data=data))
    entry = consumption_service.create_batch_consumption_entry(
        obj, consumed_quantity=cleaned["quantity"], unit=cleaned["unit"],
        consumed_at=cleaned["consumed_at"], meal_category=cleaned["meal_category"])
    return Response({"data": row(entry, ENTRY)}, status=201)


@endpoint(["GET", "POST"])
def consumption(request):
    if request.method == "GET":
        qs = (consumption_service.get_consumption_entries_for_date(reporting_date(request))
              if "date" in request.query_params else models.ConsumptionEntry.objects.all())
        return page(request, qs, ENTRY)
    data = payload(request, ("food_item", "quantity", "unit", "consumed_at", "meal_category", "price_observation"))
    cleaned = valid(forms.ConsumptionEntryForm(data=data))
    entry = consumption_service.create_consumption_entry(
        **{k: cleaned[k] for k in ("food_item", "quantity", "unit", "consumed_at", "meal_category", "price_observation")})
    return Response({"data": row(entry, ENTRY)}, status=201)


@endpoint(["POST"])
def quick_add(request):
    fields = ("source_name", "consumed_at", "meal_category", "quantity", "unit", "calories",
              "protein", "carbohydrates", "fat", "estimated_cost", "currency")
    cleaned = valid(forms.QuickAddConsumptionForm(data=payload(request, fields)))
    entry = consumption_service.create_quick_add_entry(**cleaned)
    return Response({"data": row(entry, ENTRY)}, status=201)


@endpoint(["GET", "PATCH", "DELETE"])
def consumption_detail(request, pk):
    entries = models.ConsumptionEntry.objects
    if request.method in ("PATCH", "DELETE"):
        entries = entries.select_for_update()
    obj = get_object_or_404(entries, pk=pk)
    fields = forms.ConsumptionMetadataForm.Meta.fields
    if request.method == "DELETE":
        data = confirmed_payload(request, ())
        check_version(obj, fields, data.get("expected_version"))
        obj.delete()
        return Response({"data": {"id": pk, "deleted": True}})
    if request.method == "PATCH":
        edit_fields = tuple(forms.QuickAddConsumptionForm.base_fields) if obj.is_quick_add else tuple(fields)
        changes = dict(payload(request, (*edit_fields, "expected_version")))
        expected = changes.pop("expected_version", None)
        if not changes:
            raise ValidationError({"non_field_errors": ["Provide at least one field."]})
        check_version(obj, fields, expected)
        if "consumed_at" in changes:
            changes["consumed_at"] = edit_datetime(changes["consumed_at"], "consumed_at")
        if obj.is_quick_add and set(changes) - set(fields):
            data = model_to_dict(obj, fields=edit_fields)
            data.update(changes)
            cleaned = valid(forms.QuickAddConsumptionForm(data=data, instance=obj))
            obj = consumption_service.update_quick_add_entry(obj, **cleaned)
        else:
            data = model_to_dict(obj, fields=fields)
            data.update(changes)
            cleaned = valid(forms.ConsumptionMetadataForm(data=data, instance=obj))
            obj = consumption_service.update_consumption_entry(
                obj, consumed_at=cleaned["consumed_at"], meal_category=cleaned["meal_category"])
        obj.refresh_from_db()
        return Response({"data": {**row(obj, ENTRY), "edit_token": edit_state(obj, fields)["edit_token"]}})
    if request.query_params.get("edit_state") == "1":
        return Response({"data": edit_state(obj, fields)})
    return Response({"data": row(obj, ENTRY)})


@endpoint(["POST"])
def consumption_recalculate(request, pk):
    obj = get_object_or_404(models.ConsumptionEntry.objects.select_for_update(), pk=pk)
    fields = forms.ConsumptionMetadataForm.Meta.fields
    permitted = ("food_item", "quantity", "unit", "price_observation", "consumed_at", "meal_category")
    changes = confirmed_payload(request, permitted)
    changes.pop("confirm")
    check_version(obj, fields, changes.pop("expected_version", None))
    if obj.is_quick_add or obj.meal_prep_batch_id is not None or obj.food_item_id is None:
        raise ValidationError({"non_field_errors": ["This entry cannot be recalculated from catalogue values."]})
    if "consumed_at" in changes:
        changes["consumed_at"] = edit_datetime(changes["consumed_at"], "consumed_at")
    data = model_to_dict(obj, fields=permitted)
    data.update(changes)
    cleaned = valid(forms.ConsumptionEntryForm(data=data, instance=obj))
    obj = consumption_service.recalculate_consumption_entry(
        obj, **{key: cleaned[key] for key in permitted}, confirmed=True)
    obj.refresh_from_db()
    return Response({"data": {**row(obj, ENTRY), "edit_token": edit_state(obj, fields)["edit_token"]}})


@endpoint(["GET", "POST"])
def purchases(request):
    if request.method == "GET":
        qs = (purchase_service.get_food_purchases_for_date(reporting_date(request))
              if "date" in request.query_params else models.FoodPurchase.objects.all())
        return page(request, qs, PURCHASE)
    data = payload(request, forms.FoodPurchaseForm.Meta.fields)
    cleaned = valid(forms.FoodPurchaseForm(data=data))
    obj = purchase_service.create_food_purchase(**cleaned)
    return Response({"data": row(obj, PURCHASE)}, status=201)


@endpoint(["GET"])
def purchase(request, pk):
    return Response({"data": row(get_object_or_404(models.FoodPurchase, pk=pk), PURCHASE)})


def reporting_date(request):
    if len(request.query_params.getlist("date")) > 1:
        raise ValidationError({"date": ["Provide one date."]})
    raw = request.query_params.get("date")
    if raw is None:
        return timezone.localdate()
    try:
        if (len(raw) != 10 or raw[4] != "-" or raw[7] != "-"
                or not (raw[:4] + raw[5:7] + raw[8:]).isascii()
                or not (raw[:4] + raw[5:7] + raw[8:]).isdigit()):
            raise ValueError
        return date.fromisoformat(raw)
    except ValueError:
        raise ValidationError({"date": ["Use YYYY-MM-DD."]})


@endpoint(["GET"])
def summary(request):
    day = reporting_date(request)
    totals = consumption_service.get_daily_summary(day)
    data = json_value(totals)
    data["purchases_by_currency"] = json_value(purchase_service.get_purchase_totals_for_date(day))
    data["date"] = day.isoformat()
    return Response({"data": data})


@endpoint(["GET"])
def cost_history(request):
    day = reporting_date(request)
    # This service returns a date-scoped in-memory list; bound the exposed page.
    cursor = request.query_params.get("offset", "0")
    if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 8:
        raise ValidationError({"offset": ["Invalid offset."]})
    offset = int(cursor)
    events = history_service.get_food_cost_events_for_date(day)
    return Response({"data": json_value(events[offset:offset + 50]),
                     "next": str(offset + 50) if len(events) > offset + 50 else None})
