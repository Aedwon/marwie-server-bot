from __future__ import annotations

import logging

import discord

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.features.configuration.schemas import ReputationThresholds
from marwie_bot.features.configuration.service import FeatureConfigService, ResourceService

logger = logging.getLogger(__name__)

_ROLE_KEYS = {
    "builder": ResourceKey.BUILDER_ROLE,
    "contributor": ResourceKey.CONTRIBUTOR_ROLE,
    "mentor": ResourceKey.MENTOR_ROLE,
}


class ReputationRoleSyncService:
    """Synchronize Discord reputation tier roles for a guild member."""

    def __init__(
        self,
        resources: ResourceService,
        features: FeatureConfigService,
    ) -> None:
        self.resources = resources
        self.features = features

    async def sync_member(self, member: discord.Member, points: int) -> None:
        config = await self.features.get(member.guild.id, FeatureName.REPUTATION)
        thresholds = ReputationThresholds.from_config(config.config).to_dict()
        for tier, key in _ROLE_KEYS.items():
            resource = await self.resources.get(member.guild.id, key)
            role = member.guild.get_role(resource.discord_id) if resource else None
            if role is None:
                continue
            should_have = points >= thresholds[tier]
            try:
                if should_have and role not in member.roles:
                    await member.add_roles(role, reason="Reputation threshold reached")
                elif not should_have and role in member.roles:
                    await member.remove_roles(role, reason="Reputation threshold no longer met")
            except discord.HTTPException as error:
                logger.warning(
                    "Could not sync reputation role %s for member %s in guild %s: %s",
                    role.id,
                    member.id,
                    member.guild.id,
                    error,
                )
