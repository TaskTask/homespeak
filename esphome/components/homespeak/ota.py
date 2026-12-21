# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""`ota: - platform: homespeak`: ESPHome's OTA backend with nothing listening (esphome/ota/off.yaml).

ESPHome only builds its OTA backend (components/ota) when `ota:` has a platform, and FutureProofHomes' XMOS flasher
needs that backend. Their `esphome` platform would also open a port on the LAN that takes firmware with a password
built into the image, so it is taken out, and this one stands in: it adds no port, no password and no action, only
the backend. Updates come by Homespeak's signed pull path (docs/plans/firmware-updates.md).
"""
import esphome.codegen as cg
from esphome.components.ota import BASE_OTA_SCHEMA, OTAComponent, ota_to_code
import esphome.config_validation as cv
from esphome.const import CONF_ID

CODEOWNERS = []

homespeak_ns = cg.esphome_ns.namespace("homespeak")
BackendOnlyOTA = homespeak_ns.class_("BackendOnlyOTA", OTAComponent)

CONFIG_SCHEMA = (
    cv.Schema({cv.GenerateID(): cv.declare_id(BackendOnlyOTA)})
    .extend(BASE_OTA_SCHEMA)
    .extend(cv.COMPONENT_SCHEMA)
)


async def to_code(config):
    cg.add_global(cg.RawStatement('#include "esphome/components/homespeak/backend_ota.h"'))
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    await ota_to_code(var, config)
