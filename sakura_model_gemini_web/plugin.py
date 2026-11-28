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
        profile_id = settings["profileId"]
        driver = self.profiles.driver_for(profile_id, settings.get("cdpUrl"))
        exec_settings = dict(settings)
        if kwargs.get("operation", "generate") == "generate":
            exec_settings["sessionStore"] = self.profiles.session_store_for(profile_id)
        return execute_transport(driver, exec_settings, request, **kwargs)

    def diagnostic_secrets(self, settings):
        return ()
