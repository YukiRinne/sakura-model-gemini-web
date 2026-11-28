"""Native Sakura ModelProvider plugin backed by Gemini Web via local CDP."""

from __future__ import annotations

from sakura_model_provider import ModelProvider

try:
    from .profiles import SERVICE_KEY, GeminiWebProfiles
    from .transport import execute as execute_transport
except ImportError:
    from profiles import SERVICE_KEY, GeminiWebProfiles  # type: ignore[no-redef]
    from transport import execute as execute_transport  # type: ignore[no-redef]


class GeminiWebModelPlugin(ModelProvider):
    """Exposes logged-in Gemini Web tabs directly as a Sakura ModelProvider."""

    def setup(self, context):
        profiles = GeminiWebProfiles(context)
        super().setup(context, profiles=profiles, service_key=SERVICE_KEY, label="Gemini Web")

    def execute(self, settings, request, **kwargs):
        if kwargs.get("operation") == "list_models":
            return execute_transport(None, settings, request, **kwargs)
        driver = self.profiles.driver_for(settings["profileId"], settings.get("cdpUrl"))
        return execute_transport(driver, settings, request, **kwargs)

    def diagnostic_secrets(self, settings):
        return ()
