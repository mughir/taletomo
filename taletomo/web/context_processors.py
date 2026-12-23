from taletomo.planning.models import Project
from taletomo.providers.models import ProviderConfig


def taletomo_context(request):
    """Provides global navigation, active provider, and quick novel switcher list."""
    active_provider = None
    sidebar_projects = []
    if getattr(request, "user", None) and request.user.is_authenticated:
        active_provider = ProviderConfig.objects.filter(user=request.user, is_active=True).first()
        sidebar_projects = list(
            Project.objects.filter(owner=request.user)
            .exclude(status="deleted")
            .order_by("-updated_at")
            .values("id", "title", "auto_run_status")[:30]
        )

    return {
        "active_provider": active_provider,
        "sidebar_projects": sidebar_projects,
        "app_name": "TaleTomo",
        "app_tagline": "Grow a premise into a world.",
    }
