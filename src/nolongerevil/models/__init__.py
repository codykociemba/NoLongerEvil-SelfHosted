"""SQLModel models and database engine configuration."""

from sqlmodel import SQLModel

# Import all models to ensure they're registered with SQLModel metadata
from nolongerevil.models.auth import APIKeyModel  # noqa: F401
from nolongerevil.models.control_auth import (  # noqa: F401
    ControlCredentialModel,
    ControlSessionModel,
)
from nolongerevil.models.device import DeviceObjectModel, LogModel, SessionModel  # noqa: F401
from nolongerevil.models.history import HistorySampleModel  # noqa: F401
from nolongerevil.models.integration import IntegrationConfigModel, WeatherDataModel  # noqa: F401
from nolongerevil.models.sharing import DeviceShareInviteModel, DeviceShareModel  # noqa: F401
from nolongerevil.models.user import (  # noqa: F401
    DeviceOwnerModel,
    EntryKeyModel,
    OpenModeOwnerModel,
    UserInfoModel,
)

__all__ = [
    "SQLModel",
    # Device models
    "DeviceObjectModel",
    "SessionModel",
    "LogModel",
    # History models
    "HistorySampleModel",
    # User models
    "UserInfoModel",
    "EntryKeyModel",
    "DeviceOwnerModel",
    "OpenModeOwnerModel",
    # Auth models
    "APIKeyModel",
    "ControlCredentialModel",
    "ControlSessionModel",
    # Sharing models
    "DeviceShareModel",
    "DeviceShareInviteModel",
    # Integration models
    "IntegrationConfigModel",
    "WeatherDataModel",
]
