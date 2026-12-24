from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str = ""
    default_model: str = "gpt-4o-mini"
    subagent_model: str = "gpt-6.3-astra"
    subagent_reasoning_effort: str = "auto"
    vision_model: str = ""
    image_model: str = "dall-e-3"
    reasoning_effort: str = "auto"
    stt_model: str = "whisper-1"
    tts_model: str = "tts-1"
    tts_voice: str = "alloy"

    app_auth_token: str = ""

    searxng_url: str = ""
    tavily_api_key: str = ""

    ntfy_url: str = ""
    ntfy_topic: str = ""

    database_path: str = "./data/mygrok.db"
    workspace_path: str = "./workspace"
    senmaas_cred_dir: str = "/app/senmaas-cred"
    timezone: str = "America/Toronto"

    def resolved_vision_model(self, override: str | None = None) -> str:
        if override:
            return override
        return self.vision_model or self.default_model


settings = Settings()
