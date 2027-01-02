from django.urls import path

from . import views

app_name = "food_api"
urlpatterns = [
    path("items/", views.items, name="items"),
    path("items/<int:pk>/", views.item, name="item"),
    path("items/<int:pk>/prices/", views.prices, name="prices"),
    path("items/<int:pk>/prices/<int:price_pk>/", views.price, name="price"),
    path("items/<int:pk>/calculate/", views.calculate, name="calculate"),
    path("recipes/", views.recipes, name="recipes"),
    path("recipes/<int:pk>/", views.recipe, name="recipe"),
    path("recipes/<int:pk>/ingredients/", views.recipe_ingredients, name="recipe-ingredients"),
    path("recipes/<int:pk>/ingredients/<int:ingredient_pk>/", views.recipe_ingredient, name="recipe-ingredient"),
    path("batches/", views.batches, name="batches"),
    path("batches/<int:pk>/", views.batch, name="batch"),
    path("batches/<int:pk>/ingredients/", views.batch_ingredients, name="batch-ingredients"),
    path("batches/<int:pk>/consumption/", views.batch_consumption, name="batch-consumption"),
    path("consumption/", views.consumption, name="consumption"),
    path("consumption/quick-add/", views.quick_add, name="quick-add"),
    path("consumption/<int:pk>/", views.consumption_detail, name="consumption-detail"),
    path("consumption/<int:pk>/recalculate/", views.consumption_recalculate, name="consumption-recalculate"),
    path("purchases/", views.purchases, name="purchases"),
    path("purchases/<int:pk>/", views.purchase, name="purchase"),
    path("summary/", views.summary, name="summary"),
    path("cost-history/", views.cost_history, name="cost-history"),
]
