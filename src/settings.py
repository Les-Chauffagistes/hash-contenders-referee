from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    api_url: str
    auth_api_url: str
    jwt_secret: str
    server_port: int
    frontend_url: str
    pool_api_url: str
    # Synchronisation des flux d'une bataille: écart max de temps de share toléré entre deux flux, et durée
    # sans activité au bout de laquelle un flux (mort ou bloqué) n'est plus attendu.
    stream_sync_tolerance_s: float = 60.0
    stream_sync_stall_s: float = 30.0

    model_config = {"env_file": ".env", "extra": "allow"}


settings = Settings()  # type: ignore[call-arg]
