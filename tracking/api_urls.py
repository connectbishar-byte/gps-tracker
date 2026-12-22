from django.urls import path
from rest_framework.routers import DefaultRouter

from . import alerts_views, api, dispatch, driverscore, fleet, incidents, maintenance, places, timeline_views, vehicledash

router = DefaultRouter()
router.register("devices", api.DeviceViewSet, basename="device")
router.register("records", api.RecordViewSet, basename="record")
router.register("packets", api.PacketViewSet, basename="packet")
router.register("connections", api.ConnectionViewSet, basename="connection")
router.register("tests", api.TestRunViewSet, basename="testrun")
router.register("drivers", fleet.DriverViewSet, basename="driver")
router.register("assignments", fleet.AssignmentViewSet, basename="assignment")
router.register("documents", fleet.DocumentViewSet, basename="document")
router.register("incidents", incidents.IncidentViewSet, basename="incident")
router.register("maintenance-plans", maintenance.PlanViewSet, basename="maintenanceplan")
router.register("work-orders", maintenance.WorkOrderViewSet, basename="workorder")
router.register("expenses", maintenance.ExpenseViewSet, basename="expense")
router.register("jobs", dispatch.JobViewSet, basename="job")
router.register("places", places.SavedPlaceViewSet, basename="place")

urlpatterns = [
    path("auth/token/", api.TokenView.as_view(), name="api_token"),
    path("auth/me/", api.me, name="api_me"),
    path("port-events/", api.port_events, name="api_port_events"),
    path("receiver/", api.receiver, name="api_v1_receiver"),
    path("whatsapp/send-text/", alerts_views.api_send_text, name="api_whatsapp_send_text"),
    path("whatsapp/send-media/", alerts_views.api_send_media, name="api_whatsapp_send_media"),
    path("whatsapp/send-certificate/", alerts_views.api_send_media, name="api_whatsapp_send_certificate"),
    path("whatsapp/send-template/", alerts_views.api_send_template, name="api_whatsapp_send_template"),
    path("whatsapp/send-message/", alerts_views.api_send_message, name="api_whatsapp_send_message"),
    path("whatsapp/send-image-message/", alerts_views.api_send_image, name="api_whatsapp_send_image"),
    path("vehicles/<int:pk>/dashboard/", vehicledash.api_dashboard, name="api_vehicle_dashboard"),
    path("timeline/", timeline_views.api_timeline, name="api_timeline"),
    path("frequent-places/", timeline_views.api_frequent, name="api_frequent"),
    path("locations/<int:pk>/", timeline_views.api_location, name="api_location"),
    path("locations/<int:pk>/lookup/", timeline_views.api_lookup, name="api_location_lookup"),
    path("locations/<int:pk>/suggest/", timeline_views.api_suggest, name="api_location_suggest"),
    path("driver-scores/", driverscore.api_scores, name="api_driver_scores"),
    path("driver-scores/<str:kind>/<int:pk>/", driverscore.api_sheet, name="api_driver_sheet"),
] + router.urls
