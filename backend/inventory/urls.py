from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register("product-categories", views.ProductCategoryViewSet, basename="product-category")
router.register("products", views.ProductViewSet, basename="product")
router.register("shelves", views.ShelfViewSet, basename="shelf")
router.register("stock-movements", views.MovementViewSet, basename="stock-movement")
router.register("service-products", views.ServiceProductViewSet, basename="service-product")
router.register("suppliers", views.SupplierViewSet, basename="supplier")
router.register("purchases", views.PurchaseViewSet, basename="purchase")
router.register("product-sales", views.SaleViewSet, basename="product-sale")
router.register("stock-counts", views.CountViewSet, basename="stock-count")
router.register("stock-transfers", views.TransferViewSet, basename="stock-transfer")

urlpatterns = [path("businesses/<uuid:business_id>/", include(router.urls))]
