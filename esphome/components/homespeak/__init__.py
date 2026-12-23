# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The homespeak ESPHome component: a voice device that speaks Homespeak's own protocol (docs/protocol.md).

It pairs on /v1/pair (the code said through the speaker), then holds a wss:// link to /v1/device with the server's
certificate pin built in, streams the board's microphone while a turn is open, and plays replies, chimes, the timer
ring and sleep sounds through one speaker (16 kHz mono, mixed here). See esphome/README.md.
"""
from pathlib import Path
import re
import struct

from esphome import automation
import esphome.codegen as cg
from esphome.components import esp32, media_player, microphone, speaker
import esphome.config_validation as cv
from esphome.const import CONF_ID, CONF_MICROPHONE, CONF_SPEAKER, CONF_TRIGGER_ID
from esphome.core import HexInt

CODEOWNERS = []
DEPENDENCIES = ["microphone", "speaker", "wifi", "esp32"]
AUTO_LOAD = ["json", "mdns"]

CONF_BOARD = "board"
CONF_PIN = "pin"
CONF_SERVER = "server"
CONF_FIRMWARE_VERSION = "firmware_version"
CONF_FIRMWARE_BUILD = "firmware_build"
CONF_WAKE_WORDS = "wake_words"
CONF_MUTED = "muted"
CONF_AEC = "aec"
CONF_MIC_GAIN = "mic_gain"
CONF_ON_STATE_CHANGE = "on_state_change"
CONF_ASSETS_ID = "assets_id"
CONF_WORD = "word"
CONF_MEDIA = "media"
CONF_MEDIA_PLAYER = "media_player"
CONF_FORMATS = "formats"
CONF_RATES = "rates"
CONF_CHANNELS = "channels"
CONF_BUFFER_S = "buffer_s"
CONF_MAX_KBPS = "max_kbps"

# Music on the device (protocol 1.9, D120): the board's media player, and what it takes (caps.media in hello).
MEDIA_SCHEMA = cv.Schema(
    {
        cv.Required(CONF_MEDIA_PLAYER): cv.use_id(media_player.MediaPlayer),
        cv.Optional(CONF_FORMATS, default=["flac", "mp3", "wav"]): cv.ensure_list(
            cv.one_of("flac", "mp3", "aac", "wav", lower=True)
        ),
        cv.Optional(CONF_RATES, default=[44100, 48000]): cv.ensure_list(cv.int_range(min=8000, max=96000)),
        cv.Optional(CONF_CHANNELS, default=2): cv.int_range(min=1, max=2),
        cv.Optional(CONF_BUFFER_S, default=0.0): cv.float_range(min=0.0, max=600.0),
        cv.Optional(CONF_MAX_KBPS, default=0): cv.int_range(min=0, max=100000),
    }
)

homespeak_ns = cg.esphome_ns.namespace("homespeak")
HomespeakComponent = homespeak_ns.class_("HomespeakComponent", cg.Component)
StateChangeTrigger = homespeak_ns.class_("StateChangeTrigger", automation.Trigger.template())
WakeAction = homespeak_ns.class_("WakeAction", automation.Action)
ActionPressAction = homespeak_ns.class_("ActionPressAction", automation.Action)
SnoozeAction = homespeak_ns.class_("SnoozeAction", automation.Action)
SayPairingCodeAction = homespeak_ns.class_("SayPairingCodeAction", automation.Action)

# The device ID's prefix comes from the board and is never configurable (docs/adding-a-device.md, "The device ID"):
# the ID is the prefix and the last six hex digits of the Wi-Fi MAC, as the screens' "nightstand-d1b804".
BOARDS = {"satellite1": "satellite1-", "voice-pe": "voice-pe-", "voice-pe-8mb": "voice-pe-"}

ASSETS_DIR = Path(__file__).parent / "assets"


def _pin(value):
    value = cv.string_strict(value)
    pin = value.replace(":", "").replace(" ", "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise cv.Invalid("pin must be the server certificate's full SHA-256 (64 hex digits)")
    return pin


def _server(value):
    """Empty, or wss://host[:port] as the firmware parses it (pairing.cpp parse_server_url)."""
    value = cv.string_strict(value).strip()
    if not value:
        return value
    m = re.fullmatch(r"wss://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,62}))(?::(\d{1,5}))?/?", value)
    if not m or (m.group(2) is not None and not 1 <= int(m.group(2)) <= 65535):
        raise cv.Invalid("server must be empty (find Homespeak over mDNS) or wss://host[:port], port 1-65535")
    return value


def _word(value):
    value = cv.string_strict(value)
    if not re.fullmatch(r"[a-z0-9_]{1,32}", value):
        raise cv.Invalid("wake words are ids such as hey_jarvis")
    return value


CONFIG_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.declare_id(HomespeakComponent),
        cv.GenerateID(CONF_ASSETS_ID): cv.declare_id(cg.uint8),
        cv.Required(CONF_BOARD): cv.one_of(*BOARDS, lower=True),
        cv.Required(CONF_PIN): _pin,
        cv.Optional(CONF_SERVER, default=""): _server,
        cv.Optional(CONF_FIRMWARE_VERSION, default="dev"): cv.string_strict,
        # The CI run that built it (the release manifest's `build`): an update from Homespeak must be newer.
        cv.Optional(CONF_FIRMWARE_BUILD, default=0): cv.int_range(min=0, max=999999999),
        cv.Required(CONF_MICROPHONE): microphone.microphone_source_schema(
            min_bits_per_sample=16, max_bits_per_sample=16, min_channels=1, max_channels=1
        ),
        cv.Required(CONF_SPEAKER): cv.use_id(speaker.Speaker),
        cv.Optional(CONF_WAKE_WORDS, default=[]): cv.ensure_list(_word),
        cv.Optional(CONF_MUTED): cv.returning_lambda,
        # Report echo cancellation only once it has passed the bench test (esphome/README.md, Decisions).
        cv.Optional(CONF_AEC, default=False): cv.boolean,
        # The boost on the turn's mic audio, with a limiter just under full scale (micgain.h), so quiet speech reaches
        # speech to text loud enough and a loud word is turned down rather than clipped. 1: none.
        cv.Optional(CONF_MIC_GAIN, default=1.0): cv.float_range(min=1.0, max=16.0),
        cv.Optional(CONF_MEDIA): MEDIA_SCHEMA,
        cv.Optional(CONF_ON_STATE_CHANGE): automation.validate_automation(
            {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(StateChangeTrigger)}
        ),
    }
).extend(cv.COMPONENT_SCHEMA)


FINAL_VALIDATE_SCHEMA = cv.Schema(
    {
        cv.Required(CONF_MICROPHONE): microphone.final_validate_microphone_source_schema(
            "homespeak", sample_rate=16000
        )
    },
    extra=cv.ALLOW_EXTRA,
)


def _asset_bundle() -> bytes:
    """The clips built into the firmware, one blob: "HSA1", a count, an index of (name, offset, length), the data.

    Each clip is a 16 kHz .nsnd file in assets/ (tools/satellite1/make_assets.py makes them).
    """
    files = sorted(ASSETS_DIR.glob("*.nsnd"))
    index = b""
    data = b""
    offset = 6 + 32 * len(files)
    for f in files:
        name = f.stem.encode()
        if len(name) > 24:
            raise cv.Invalid(f"asset name too long: {f.name}")
        blob = f.read_bytes()
        index += name.ljust(24, b"\0") + struct.pack("<II", offset + len(data), len(blob))
        data += blob
    return b"HSA1" + struct.pack("<H", len(files)) + index + data


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)

    cg.add(var.set_device_prefix(BOARDS[config[CONF_BOARD]]))
    cg.add(var.set_model(config[CONF_BOARD]))
    cg.add(var.set_pin(config[CONF_PIN]))
    cg.add(var.set_server(config[CONF_SERVER]))
    cg.add(var.set_firmware_version(config[CONF_FIRMWARE_VERSION]))
    cg.add_define("HOMESPEAK_FW_BUILD", cg.RawExpression(f"{config[CONF_FIRMWARE_BUILD]}u"))
    # Updates from Homespeak go on trial: the bootloader boots an unconfirmed image once, and the component confirms
    # it (or rolls it back) itself, so this holds without ESPHome's ota: and safe_mode (which builds may leave out).
    esp32.add_idf_sdkconfig_option("CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE", True)
    # SNTP: the gateway first, then pool.ntp.org (HomespeakComponent::sntp_prefer_gateway_). lwip keeps only one
    # server by default, and quietly drops the rest the sntp clock is given.
    esp32.add_idf_sdkconfig_option("CONFIG_LWIP_SNTP_MAX_SERVERS", 3)
    cg.add(var.set_aec(config[CONF_AEC]))
    cg.add(var.set_mic_gain(config[CONF_MIC_GAIN]))
    for w in config[CONF_WAKE_WORDS]:
        cg.add(var.add_wake_word(w))

    mic_source = await microphone.microphone_source_to_code(config[CONF_MICROPHONE])
    cg.add(var.set_microphone_source(mic_source))
    spk = await cg.get_variable(config[CONF_SPEAKER])
    cg.add(var.set_speaker(spk))

    if CONF_MEDIA in config:
        m = config[CONF_MEDIA]
        cg.add_define("USE_HOMESPEAK_MEDIA")
        mp = await cg.get_variable(m[CONF_MEDIA_PLAYER])
        cg.add(var.set_media_player(mp))
        for f in m[CONF_FORMATS]:
            cg.add(var.add_media_format(f))
        for r in m[CONF_RATES]:
            cg.add(var.add_media_rate(r))
        cg.add(var.set_media_channels(m[CONF_CHANNELS]))
        cg.add(var.set_media_buffer_s(m[CONF_BUFFER_S]))
        cg.add(var.set_media_max_kbps(m[CONF_MAX_KBPS]))

    if CONF_MUTED in config:
        muted = await cg.process_lambda(config[CONF_MUTED], [], return_type=cg.bool_)
        cg.add(var.set_muted_lambda(muted))

    bundle = _asset_bundle()
    arr = cg.progmem_array(config[CONF_ASSETS_ID], [HexInt(b) for b in bundle])
    cg.add(var.set_assets(arr, len(bundle)))

    for conf in config.get(CONF_ON_STATE_CHANGE, []):
        trigger = cg.new_Pvariable(conf[CONF_TRIGGER_ID], var)
        await automation.build_automation(trigger, [], conf)

    # The link: esp_websocket_client over esp-tls (mbedTLS), the certificate checked against the pin in the
    # handshake; sounds come over esp_http_client the same way.
    esp32.add_idf_component(name="espressif/esp_websocket_client", ref=">=1.6.1")
    esp32.request_tls()
    esp32.request_http_client()
    esp32.require_certificate_bundle()  # compiles esp-tls's crt_bundle_attach hook, which the pin check uses
    esp32.require_mbedtls_sha512()      # the server's certificate is ECDSA P-384 signed with SHA-384


HOMESPEAK_ACTION_SCHEMA = automation.maybe_simple_id({cv.GenerateID(): cv.use_id(HomespeakComponent)})


@automation.register_action(
    "homespeak.wake",
    WakeAction,
    cv.Schema(
        {
            cv.GenerateID(): cv.use_id(HomespeakComponent),
            cv.Required(CONF_WORD): cv.templatable(cv.string),
        }
    ),
    synchronous=True,
)
async def wake_to_code(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    word = await cg.templatable(config[CONF_WORD], args, cg.std_string)
    cg.add(var.set_word(word))
    return var


async def _simple(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    return var


automation.register_action(
    "homespeak.action_press", ActionPressAction, HOMESPEAK_ACTION_SCHEMA, synchronous=True
)(_simple)
automation.register_action("homespeak.snooze", SnoozeAction, HOMESPEAK_ACTION_SCHEMA, synchronous=True)(_simple)
automation.register_action(
    "homespeak.say_pairing_code", SayPairingCodeAction, HOMESPEAK_ACTION_SCHEMA, synchronous=True
)(_simple)
