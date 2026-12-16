"""Configuration module for the Structural Health Monitoring (SHM) systems."""

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from pydantic_settings import BaseSettings, SettingsConfigDict


NON_PRODUCTION_ENVS = frozenset({"development", "dev", "staging", "test", "testing"})


def is_production_env(env: Optional[str] = None) -> bool:
    """Resolve runtime mode fail-closed: unknown or unrecognized ENVIRONMENT treats app as production."""
    raw = settings.ENVIRONMENT if env is None else env
    val = str(raw or "").strip().lower()
    return val not in NON_PRODUCTION_ENVS


class AppSettings(BaseSettings):
    """Centralized application settings driven by environment variables and .env."""
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env", "../../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Runtime Environment ('production' by default; unknown values fail closed to production)
    ENVIRONMENT: str = "production"

    # Server Network
    BACKEND_HOST: str = "0.0.0.0"
    BACKEND_PORT: int = 8000
    FRONTEND_PORT: int = 5173

    # Telemetry and Ingestion
    FS: float = 50.0
    WINDOW_SIZE: int = 50
    PERSISTENCE: int = 3
    T_PERSIST: float = 0.04
    DEVICE: str = "cpu"
    INGESTION_TYPE: str = "simulator"
    DEMO_MODE: bool = True

    def is_production_env(self) -> bool:
        """Unknown or unrecognized ENVIRONMENT fails closed to production."""
        return str(self.ENVIRONMENT or "").strip().lower() not in NON_PRODUCTION_ENVS

    def is_demo_mode_active(self) -> bool:
        """Demo mode is active ONLY when DEMO_MODE=true AND ENVIRONMENT is explicitly non-production."""
        return bool(self.DEMO_MODE) and (not self.is_production_env())

    # MQTT Broker & Security (credentials read from env only)
    MQTT_HOST: str = "localhost"
    MQTT_PORT: int = 1883
    MQTT_USERNAME: str = ""
    MQTT_PASSWORD: str = ""
    MQTT_TLS_ENABLED: bool = False
    MQTT_CA_CERTS: str = ""
    MQTT_QOS: int = 1
    MQTT_KEEPALIVE: int = 30

    # HTTP Frame Ingestion Auth & Limits
    SHM_API_KEY_DEFAULT: str = ""
    MAX_FRAME_PAYLOAD_BYTES: int = 2 * 1024 * 1024
    HTTP_RATE_LIMIT_RPS: float = 200.0
    IDEMPOTENCY_TTL_SECONDS: float = 300.0

    # Spool & Recovery
    SPOOL_DIR: str = "data/spool"
    SPOOL_MAX_BYTES: int = 10 * 1024 * 1024
    SPOOL_REPLAY_MINUTES: float = 10.0
    SPOOL_FSYNC_POLICY: str = "per_flush"  # per_flush | per_chunk | none
    DB_SPOOL_DIR: str = "data/spool/_db_fallback"
    DB_SPOOL_MAX_BYTES: int = 200 * 1024 * 1024

    # Batched Database Writer & TimescaleDB Policies
    RAW_CHUNK_SECONDS: float = 10.0
    RAW_RETENTION_DAYS: int = 30
    RAW_COMPRESSION_AFTER_DAYS: int = 3
    DERIVED_COMPRESSION_AFTER_DAYS: int = 7
    WRITER_QUEUE_MAX_SIZE: int = 5000
    WRITER_BATCH_SIZE: int = 500
    WRITER_FLUSH_INTERVAL_SEC: float = 1.0

    # Backpressure & Queue Sizing
    INGESTION_QUEUE_MAXSIZE: int = 512
    DETECTOR_QUEUE_MAXSIZE: int = 512

    def get_structure_api_key(self, structure_id: str) -> str:
        """Resolve per-structure HTTP ingestion API key from env."""
        env_key = f"SHM_API_KEY_{structure_id.upper().replace('-', '_')}"
        return os.environ.get(env_key, "") or os.environ.get("SHM_API_KEY_DEFAULT", self.SHM_API_KEY_DEFAULT)

    # Database & Persistence (PostgreSQL + TimescaleDB)
    DATABASE_URL: str = "postgresql+asyncpg://shm_admin:shm_secret_pass@127.0.0.1:5433/shm_digital_twin"
    DATABASE_URL_TEST: str = "postgresql+asyncpg://shm_admin:shm_secret_pass@127.0.0.1:5433/shm_digital_twin_test"
    DATABASE_APP_USER: str = "shm_app"
    DATABASE_APP_PASSWORD: str = "shm_app_pass"
    DATABASE_USE_APP_ROLE: bool = True
    DATABASE_POOL_SIZE: int = 10
    DATABASE_MAX_OVERFLOW: int = 10
    DATABASE_POOL_TIMEOUT: float = 30.0
    DATABASE_POOL_RECYCLE: int = 1800

    # Paths
    BASE_DIR: Path = Path(__file__).resolve().parent.parent.parent
    DB_PATH: str = "data/shm.db"
    ARTIFACTS_DIR: str = "artifacts"
    REPORTS_DIR: str = "reports"

    # API Prefix & Strict CORS Allow-List
    API_V1_STR: str = "/api/v1"
    CORS_ORIGINS: List[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    MAX_REQUEST_BODY_BYTES: int = 25 * 1024 * 1024  # 25 MiB (covers CAD uploads cleanly)

    # Stage 8: Authentication, JWT, Refresh Cookies, Lockout, WS Tickets & MFA
    SHM_JWT_KEYS: str = ""  # JSON map {"kid-1": "secret..."} or empty -> dev fallback outside prod
    JWT_ISSUER: str = "structureiq-api"
    JWT_AUDIENCE: str = "structureiq-dashboard"
    JWT_ACCESS_TTL_SECONDS: int = 900
    JWT_REFRESH_TTL_SECONDS: int = 604800
    LOGIN_LOCKOUT_THRESHOLD: int = 5
    LOGIN_LOCKOUT_WINDOW_SECONDS: int = 900
    LOGIN_LOCKOUT_SECONDS: int = 900
    INVITE_TTL_HOURS: int = 48
    PASSWORD_RESET_TTL_MINUTES: int = 60
    WS_TICKET_TTL_SECONDS: int = 30
    WS_MAX_CONNECTIONS_PER_USER: int = 5
    DEFAULT_ORG_ID: str = "default_org"
    LEGACY_LIFECYCLE_REMOVAL_VERSION: str = "v2.0.0"

    # Stage 7: Alert Lifecycle, Outbox Worker, Email & Webhooks (secrets via env only)
    PUBLIC_BASE_URL: str = ""
    SHM_SECRETS_KEYS: str = ""
    OUTBOX_IN_PROCESS_WORKER: bool = False
    OUTBOX_POLL_INTERVAL_SEC: float = 1.0
    OUTBOX_MAX_CONCURRENCY: int = 8
    SMTP_HOST: str = "127.0.0.1"
    SMTP_PORT: int = 1025
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = False
    SMTP_FROM: str = "alerts@structureiq.local"
    SMTP_TIMEOUT_SEC: float = 5.0
    WEBHOOK_TIMEOUT_SEC: float = 5.0
    WEBHOOK_MAX_REDIRECTS: int = 2
    WEBHOOK_MAX_RESPONSE_BYTES: int = 65536
    WEBHOOK_REPLAY_WINDOW_SEC: int = 300
    WEBHOOK_ALLOW_HTTP_TEST: bool = False
    ALERT_DEFAULT_TIMEZONE: str = "UTC"
    ALERT_DEFAULT_DIGEST_HOUR: int = 7
    ALERT_DEFAULT_DIGEST_MINUTE: int = 0
    ALERT_POLICY_PATH: str = "docs/ALERT_POLICY.md"

    def get_public_base_url(self) -> str:
        """Resolve PUBLIC_BASE_URL; fails loudly in production when unset."""
        url = (self.PUBLIC_BASE_URL or os.environ.get("PUBLIC_BASE_URL", "")).strip().rstrip("/")
        if url:
            return url
        if self.is_production_env():
            raise RuntimeError("PUBLIC_BASE_URL is required when ENVIRONMENT=production.")
        return f"http://127.0.0.1:{self.FRONTEND_PORT}"


settings = AppSettings()


@dataclass(frozen=True)
class SensorConfig:
    """Configuration class for individual sensors."""
    name: str
    description: str
    amplitude_scale: float
    noise_std: float
    mode_participation: Dict[str, float]  # participation factor for modes


@dataclass(frozen=True)
class SHMConfig:
    """Physical, signal processing, and telemetry configurations for the SHM system."""

    # Processing and sampling constants
    FS: float = settings.FS  # Sampling frequency in Hz
    DURATION_SEC: float = 600.0  # Simulation duration in seconds

    
    @property
    def num_samples(self) -> int:
        """Total number of discrete samples."""
        return int(self.FS * self.DURATION_SEC)

    # Butterworth bandpass filter parameters
    FILTER_ORDER: int = 4
    PASSBAND_HZ: Tuple[float, float] = (0.5, 18.0)

    # Base modal frequencies
    MODE_1_FREQ_HZ: float = 1.5  # Fundamental bending mode
    MODE_2_FREQ_HZ: float = 3.8  # Torsional/shear mode

    # Ambient environmental temperature limits
    TEMP_MIN_C: float = 18.0
    TEMP_MAX_C: float = 34.0
    TEMP_DIURNAL_PERIOD_SEC: float = 86400.0  # 24 hours in seconds
    TEMP_SENSITIVITY_COEFF: float = -0.001  # Frequency shift per deg C above baseline (20 deg C)

    # Sensor channel topology mapping channel ID to SensorConfig
    SENSORS: Dict[int, SensorConfig] = field(default_factory=lambda: {
        0: SensorConfig(
            name="Sensor_Abutment_Left",
            description="Vertical acceleration (az), high stiffness, low amplitude",
            amplitude_scale=0.05,
            noise_std=0.01,
            mode_participation={"mode1": 0.2, "mode2": 0.1}
        ),
        1: SensorConfig(
            name="Sensor_Pier_Left",
            description="Coupled horizontal & vertical acceleration (ax, az), foundation response",
            amplitude_scale=0.15,
            noise_std=0.02,
            mode_participation={"mode1": 0.5, "mode2": 0.4}
        ),
        2: SensorConfig(
            name="Sensor_MidSpan_Girder",
            description="Dynamic vertical deflection & bending acceleration (az), critical load zone",
            amplitude_scale=0.5,
            noise_std=0.03,
            mode_participation={"mode1": 1.0, "mode2": 0.6}
        ),
        3: SensorConfig(
            name="Sensor_Pier_Right",
            description="Symmetric support foundation response (coupled ax, az)",
            amplitude_scale=0.15,
            noise_std=0.02,
            mode_participation={"mode1": 0.5, "mode2": 0.4}
        ),
        4: SensorConfig(
            name="Sensor_Ambient_Temp",
            description="Diurnal ambient thermal variation field in degrees Celsius",
            amplitude_scale=0.0,
            noise_std=0.0,
            mode_participation={}
        )
    })

    # Damage simulation triggers
    DAMAGE_START_TIME_SEC: float = 480.0  # Inject damage in the final 20%
    
    # Scenario A: Stiffness loss at MidSpan
    SCENARIO_A_MOD_1_TARGET_FREQ_HZ: float = 1.1  # Mode 1 frequency drop
    SCENARIO_A_MID_SPAN_MULT_FACTOR: float = 2.5  # Amplitude magnification

    # Scenario B: Pier settlement / tilting
    SCENARIO_B_PIER_OFFSET: float = 0.15          # Step offset change in signal
    SCENARIO_B_PIER_NOISE_MULT: float = 3.0       # Noise standard deviation multiplier

    @property
    def channel_names(self) -> List[str]:
        """Ordered list of sensor channel names matching IDs 0 to 4."""
        return [self.SENSORS[i].name for i in sorted(self.SENSORS.keys())]
