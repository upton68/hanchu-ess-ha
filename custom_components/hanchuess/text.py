"""Text platform for Hanchuess - Octopus postcode."""
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HanchuessConfigEntry
from .settings_12k import is_12k_s
from .strategy_entity import strategy_texts


async def async_setup_entry(
    hass: HomeAssistant, entry: HanchuessConfigEntry, async_add_entities: AddEntitiesCallback
):
    if is_12k_s(entry):
        return
    async_add_entities(strategy_texts(entry))
