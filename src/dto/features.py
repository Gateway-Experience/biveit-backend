# Feature flag typing (services/features, controllers/admin): the request CONTRACT for switching one.

from pydantic import BaseModel, StrictBool


class SetFeatureRequest(BaseModel):
    """PUT /admin/features/{key} body."""

    model_config = {"extra": "forbid"}

    enabled: StrictBool
