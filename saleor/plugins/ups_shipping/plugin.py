# plugins/ups_shipping/plugin.py
import base64
import json
import logging
import uuid
from decimal import Decimal
from typing import Dict, List, Optional, Any, Tuple

import graphene
import requests
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from prices import Money
from saleor.plugins.base_plugin import BasePlugin, ConfigurationTypeField
from saleor.shipping.interface import ShippingMethodData
from math import ceil

logger = logging.getLogger(__name__)


class UPSShippingPlugin(BasePlugin):
    """
    UPS Shipping plugin that:
      1) Tries to fit items into standard UPS boxes (Express S/M/L, 10kg, 25kg, Tube, Pak)
      2) Falls back to YOUR_PACKAGING with the same dimensional aggregation pattern as your FedEx code
      3) Calls UPS Rating API (DAPI) with RequestOption="Shop" to fetch all services
      4) Computes billable weight using DIM rules (default divisor 139, configurable)
      5) Creates label via UPS Shipping API when order is fully paid
    """

    PLUGIN_ID = "plugin.ups.shipping"
    PLUGIN_NAME = "UPS Shipping"
    DEFAULT_ACTIVE = True

    # Snapshots (for later label creation)
    SNAPSHOT_META_KEY = "ups_rate_snapshot_v1"

    DEFAULT_CONFIGURATION = [
        # Auth
        {
            "name": "client_id",
            "value": "",
            "type": ConfigurationTypeField.SECRET,
            "help_text": "UPS OAuth2 Client ID",
            "label": "Client ID",
        },
        {
            "name": "client_secret",
            "value": "",
            "type": ConfigurationTypeField.SECRET,
            "help_text": "UPS OAuth2 Client Secret",
            "label": "Client Secret",
        },
        {
            "name": "account_number",
            "value": "",
            "type": ConfigurationTypeField.SECRET,
            "help_text": "UPS Account Number (ShipperNumber)",
            "label": "Account Number",
        },
        # Shipper / origin
        {
            "name": "origin_postal_code",
            "value": "",
            "type": ConfigurationTypeField.STRING,
            "help_text": "Origin postal/zip code for shipping calculations",
            "label": "Origin Postal Code",
        },
        {
            "name": "origin_country_code",
            "value": "US",
            "type": ConfigurationTypeField.STRING,
            "help_text": "Origin country code (e.g., US, CA, GB)",
            "label": "Origin Country Code",
        },
        {
            "name": "origin_city",
            "value": "",
            "type": ConfigurationTypeField.STRING,
            "help_text": "Origin city (recommended for better quotes)",
            "label": "Origin City",
        },
        {
            "name": "origin_state",
            "value": "",
            "type": ConfigurationTypeField.STRING,
            "help_text": "Origin state/province code (e.g., CA, NY, ON)",
            "label": "Origin State",
        },
        # NEW: Shipper contact/address for Ship API
        # {
        #     "name": "shipper_person_name",
        #     "value": "",
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Shipper contact person name (UPS Ship API)",
        #     "label": "Shipper Person Name",
        # },
        # {
        #     "name": "shipper_company_name",
        #     "value": "",
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Shipper company name (UPS Ship API)",
        #     "label": "Shipper Company Name",
        # },
        # {
        #     "name": "shipper_phone",
        #     "value": "",
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Shipper phone (E.164 preferred)",
        #     "label": "Shipper Phone",
        # },
        # {
        #     "name": "shipper_email",
        #     "value": "",
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Shipper email",
        #     "label": "Shipper Email",
        # },
        # {
        #     "name": "origin_street1",
        #     "value": "",
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Origin street line 1",
        #     "label": "Origin Street 1",
        # },
        # {
        #     "name": "origin_street2",
        #     "value": "",
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Origin street line 2 (optional)",
        #     "label": "Origin Street 2",
        # },
        # Rate behavior
        {
            "name": "dim_divisor",
            "value": "139",
            "type": ConfigurationTypeField.STRING,
            "help_text": "DIM divisor for billable weight (139 typical; 166 for Retail).",
            "label": "DIM Divisor",
        },
        {
            "name": "use_residential",
            "value": "true",
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "Treat destination as Residential for rating.",
            "label": "Residential Destination",
        },
        {
            "name": "use_saturday_delivery",
            "value": "false",
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "Request Saturday delivery (where supported).",
            "label": "Saturday Delivery",
        },
        {
            "name": "use_negotiated_rates",
            "value": "true",
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "If enabled, request negotiated/account rates.",
            "label": "Negotiated Rates",
        },
        # Env
        {
            "name": "ups_environment",
            "value": "production",  # or "sandbox"
            "type": ConfigurationTypeField.STRING,
            "help_text": "UPS environment: production or sandbox",
            "label": "UPS Environment",
        },
    ]

    CONFIG_STRUCTURE = {
        "client_id": {
            "type": ConfigurationTypeField.SECRET,
            "help_text": "UPS OAuth2 Client ID",
            "label": "Client ID",
        },
        "client_secret": {
            "type": ConfigurationTypeField.SECRET,
            "help_text": "UPS OAuth2 Client Secret",
            "label": "Client Secret",
        },
        "account_number": {
            "type": ConfigurationTypeField.SECRET,
            "help_text": "UPS Account Number (ShipperNumber)",
            "label": "Account Number",
        },
        "origin_postal_code": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "Origin postal/zip code for shipping calculations",
            "label": "Origin Postal Code",
        },
        "origin_country_code": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "Origin country code (e.g., US, CA, GB)",
            "label": "Origin Country Code",
        },
        "origin_city": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "Origin city (recommended for better quotes)",
            "label": "Origin City",
        },
        "origin_state": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "Origin state/province code (e.g., CA, NY, ON)",
            "label": "Origin State",
        },
        # "shipper_person_name": {
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Shipper contact person name (UPS Ship API)",
        #     "label": "Shipper Person Name",
        # },
        # "shipper_company_name": {
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Shipper company name (UPS Ship API)",
        #     "label": "Shipper Company Name",
        # },
        # "shipper_phone": {
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Shipper phone (E.164 preferred)",
        #     "label": "Shipper Phone",
        # },
        # "shipper_email": {
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Shipper email",
        #     "label": "Shipper Email",
        # },
        # "origin_street1": {
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Origin street line 1",
        #     "label": "Origin Street 1",
        # },
        # "origin_street2": {
        #     "type": ConfigurationTypeField.STRING,
        #     "help_text": "Origin street line 2 (optional)",
        #     "label": "Origin Street 2",
        # },
        "dim_divisor": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "DIM divisor for billable weight (139 typical; 166 for Retail).",
            "label": "DIM Divisor",
        },
        "use_residential": {
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "Treat destination as Residential for rating.",
            "label": "Residential Destination",
        },
        "use_saturday_delivery": {
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "Request Saturday delivery (where supported).",
            "label": "Saturday Delivery",
        },
        "use_negotiated_rates": {
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "If enabled, request negotiated/account rates.",
            "label": "Negotiated Rates",
        },
        "ups_environment": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "UPS environment: production or sandbox",
            "label": "UPS Environment",
        },
    }

    # ---- UPS Standard Packages (inches; typical limits) ----
    UPS_BOXES: Dict[str, Dict[str, float]] = {
        "UPS_EXPRESS_BOX_SMALL":  {"l": 13.0,  "w": 11.0,  "h": 2.0,  "max_lb": 30.0},
        "UPS_EXPRESS_BOX_MEDIUM": {"l": 15.0,  "w": 11.0,  "h": 3.0,  "max_lb": 30.0},
        "UPS_EXPRESS_BOX_LARGE":  {"l": 18.0,  "w": 13.0,  "h": 3.0,  "max_lb": 30.0},
        "UPS_10KG_BOX":           {"l": 16.0,  "w": 13.0,  "h": 10.0, "max_lb": 22.0},
        "UPS_25KG_BOX":           {"l": 19.0,  "w": 17.0,  "h": 14.0, "max_lb": 55.0},
        "UPS_EXPRESS_TUBE":       {"l": 38.0,  "w": 6.0,   "h": 6.0,  "max_lb": 70.0},
        "UPS_EXPRESS_PAK":        {"l": 16.0,  "w": 12.75, "h": 0.5,  "max_lb": 5.0},
    }

    UPS_SERVICE_NAMES = {
        "01": "UPS Next Day Air",
        "02": "UPS 2nd Day Air",
        "03": "UPS Ground",
        "12": "UPS 3 Day Select",
        "13": "UPS Next Day Air Saver",
        "14": "UPS Next Day Air Early",
        "54": "UPS Worldwide Express Plus",
        "65": "UPS Worldwide Saver",
        "07": "UPS Worldwide Express",
        "08": "UPS Worldwide Expedited",
        "11": "UPS Standard",
        "59": "UPS 2nd Day Air A.M.",
    }

    # Hard carrier constraints
    MAX_WEIGHT_LB = 150.0
    MAX_LENGTH_IN = 108.0
    MAX_LENGTH_PLUS_GIRTH_IN = 165.0  # L + 2W + 2H

    def __init__(self, *, configuration, active, channel=None, requestor_getter=None, db_config=None, allow_replica=True):
        super().__init__(configuration=configuration, active=active, channel=channel,
                         requestor_getter=requestor_getter, db_config=db_config, allow_replica=allow_replica)
        self.cfg = {item["name"]: item["value"] for item in self.configuration}

    # ------------------------- Helpers -------------------------

    def _get(self, key: str, default: str = "") -> str:
        if (val := self.cfg.get(key)) not in (None, ""):
            return str(val)
        return str(getattr(settings, f"UPS_{key.upper()}", default))

    @classmethod
    def validate_plugin_configuration(cls, plugin_configuration, **kwargs):
        if not plugin_configuration.active:
            return
        config = {i["name"]: i["value"] for i in plugin_configuration.configuration}
        required = ["client_id", "client_secret", "account_number", "origin_postal_code", "origin_country_code"]
        missing = []
        for r in required:
            if not (config.get(r) or getattr(settings, f"UPS_{r.upper()}", "")):
                missing.append(r)
        if missing:
            raise ValidationError(f"UPS plugin missing required config: {', '.join(missing)}")

    # --------- Conversions ---------
    @staticmethod
    def _in_to_cm(v: float) -> float:
        return float(v) * 2.54

    @staticmethod
    def _kg_to_lb(v: float) -> float:
        return float(v) * 2.2046226218

    @staticmethod
    def _round_up(number: float, digits: int = 0) -> float:
        from math import ceil, pow
        factor = pow(10, digits)
        return ceil(number * factor) / factor

    # --------- OAuth2 (UPS) ---------
    def _ups_token(self) -> Optional[str]:
        cache_key = "ups_access_token"
        token = cache.get(cache_key)
        if token:
            return token

        env = self._get("ups_environment", "production").lower()
        base = "https://onlinetools.ups.com" if env == "production" else "https://wwwcie.ups.com"
        logger.info(f"Fetching new UPS token from {base}/security/v1/oauth/token")
        url = f"{base}/security/v1/oauth/token"

        client_id = self._get("client_id")
        client_secret = self._get("client_secret")
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()

        try:
            resp = requests.post(
                url,
                headers={
                    "Authorization": f"Basic {basic}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": "client_credentials"},
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()
            token = data.get("access_token")
            if token:
                cache.set(cache_key, token, 3300)
            return token
        except Exception as e:
            logger.error(f"UPS OAuth error: {e}")
            return None

    # ----------------- Dimension fetch (reuse variant parsing) -----------------
    def _get_all_variant_dimensions_bulk(self, checkout):
        """
        Reads variant attributes length_in, width_in, height_in (inches),
        stores cm internally; convert back to inches for UPS payload.
        """
        variants = [l.variant for l in checkout.lines.all()]
        if not variants:
            return {}
        attribute_map = {"length_in", "width_in", "height_in"}

        variants_with_attrs = type(variants[0]).objects.filter(
            id__in=[v.id for v in variants]
        ).prefetch_related("attributes__assignment__attribute", "attributes__values")

        out = {}
        for v in variants_with_attrs:
            dims = {"length": 0.0, "width": 0.0, "height": 0.0}
            for attr in v.attributes.all():
                slug = attr.assignment.attribute.slug
                if slug in attribute_map:
                    val = attr.values.first()
                    try:
                        in_val = float(val.name)
                        if slug == "length_in":
                            dims["length"] = self._in_to_cm(in_val)
                        elif slug == "width_in":
                            dims["width"] = self._in_to_cm(in_val)
                        elif slug == "height_in":
                            dims["height"] = self._in_to_cm(in_val)
                    except Exception:
                        pass
            out[v.id] = dims
        return out

    # ----------------- Packaging: UPS-first, then YOUR_PACKAGING fallback -----------------
    def _sort_expand_items(self, checkout) -> List[Dict[str, Any]]:
        items = []
        dims_map = self._get_all_variant_dimensions_bulk(checkout)
        for line in checkout.lines.all():
            qty = int(line.quantity or 0)
            if qty <= 0:
                continue

            # Weight: normalize to kg; later convert to lb
            w = 0.1  # default kg
            if line.variant.weight:
                wt = line.variant.weight
                if hasattr(wt, "value"):
                    w = float(wt.value)
                    if hasattr(wt, "unit") and "g" in str(wt.unit).lower():
                        w = w / 1000.0
                else:
                    w = float(wt)

            dims_cm = dims_map.get(line.variant.id, {"length": 0, "width": 0, "height": 0})
            L = dims_cm["length"] or 15.0
            W = dims_cm["width"] or 15.0
            H = dims_cm["height"] or 2.5

            # normalize orientation: L >= W >= H
            dims_sorted = sorted([L, W, H], reverse=True)
            L, W, H = dims_sorted

            for _ in range(qty):
                items.append(
                    {
                        "length_cm": L,
                        "width_cm": W,
                        "height_cm": H,
                        "weight_kg": float(w),
                        "variant_id": line.variant.id,
                    }
                )

        # Sort by volume desc
        items.sort(key=lambda x: x["length_cm"] * x["width_cm"] * x["height_cm"], reverse=True)
        return items

    def _fits_in_ups_box(self, item_in: Dict[str, float], box: Dict[str, float]) -> bool:
        # Convert item to inches for UPS comparison
        L = item_in["length_cm"] / 2.54
        W = item_in["width_cm"] / 2.54
        H = item_in["height_cm"] / 2.54
        dims_item = sorted([L, W, H], reverse=True)
        dims_box = sorted([box["l"], box["w"], box["h"]], reverse=True)

        weight_lb = self._kg_to_lb(item_in["weight_kg"])
        if weight_lb > box["max_lb"]:
            return False

        # Hard carrier constraints
        if weight_lb > self.MAX_WEIGHT_LB:
            return False
        if dims_item[0] > self.MAX_LENGTH_IN:
            return False
        if (dims_item[0] + 2 * dims_item[1] + 2 * dims_item[2]) > self.MAX_LENGTH_PLUS_GIRTH_IN:
            return False

        return all(a <= b for a, b in zip(dims_item, dims_box))

    def _try_pack_into_ups_boxes(self, items: List[Dict[str, Any]]) -> Optional[Tuple[str, Dict[str, Any]]]:
        """
        Try to place *combined* items into the smallest UPS box that can fit.
        Strategy (fast + conservative): stack heights, max length/width across items.
        """
        if not items:
            return None

        combined = {"length_cm": 0.0, "width_cm": 0.0, "height_cm": 0.0, "weight_kg": 0.0}
        for it in items:
            combined["length_cm"] = max(combined["length_cm"], it["length_cm"])
            combined["width_cm"] = max(combined["width_cm"], it["width_cm"])
            combined["height_cm"] += it["height_cm"]
            combined["weight_kg"] += it["weight_kg"]

        candidates = []
        for code, bx in self.UPS_BOXES.items():
            if self._fits_in_ups_box(combined, bx):
                vol = bx["l"] * bx["w"] * bx["h"]
                candidates.append((code, vol, bx))

        if not candidates:
            return None

        candidates.sort(key=lambda t: t[1])
        best_code, _, best_box = candidates[0]
        return best_code, {
            "length_cm": best_box["l"] * 2.54,
            "width_cm": best_box["w"] * 2.54,
            "height_cm": best_box["h"] * 2.54,
            "units": "CM",
        }

    def _fallback_your_packaging(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Mirrors your FedEx YOUR_PACKAGING aggregation (max L/W, sum H), clamped to UPS max limits.
        """
        if not items:
            return {"length": 30, "width": 30, "height": 15, "units": "CM"}

        L = max(it["length_cm"] for it in items)
        W = max(it["width_cm"] for it in items)
        H = sum(it["height_cm"] for it in items)

        # clamp to carrier absolute max (inches -> cm)
        L = max(15.0, min(self.MAX_LENGTH_IN * 2.54, L))
        W = max(15.0, min(self.MAX_LENGTH_IN * 2.54, W))
        H = max(3.0, min(self.MAX_LENGTH_IN * 2.54, H))

        return {"length": int(self._round_up(L)), "width": int(self._round_up(W)), "height": int(self._round_up(H)), "units": "CM"}

    def _choose_packaging(self, checkout) -> Tuple[str, Dict[str, Any], float]:
        """
        Returns: (packaging_code, dimensions_payload_cm, total_weight_kg)
        """
        items = self._sort_expand_items(checkout)
        total_weight_kg = sum(i["weight_kg"] for i in items) or 0.1

        ups_fit = self._try_pack_into_ups_boxes(items)
        if ups_fit:
            code, dims_cm = ups_fit
            logger.info(f"UPS: selected standard box {code} with dims(cm)={dims_cm}")
            return code, {
                "length": int(self._round_up(dims_cm["length_cm"])),
                "width": int(self._round_up(dims_cm["width_cm"])),
                "height": int(self._round_up(dims_cm["height_cm"])),
                "units": "CM",
            }, total_weight_kg

        dims = self._fallback_your_packaging(items)
        logger.info(f"UPS: fallback YOUR_PACKAGING dims(cm)={dims}")
        return "YOUR_PACKAGING", dims, total_weight_kg

    # ----------------- DIM weight & billable -----------------
    def _billable_weight_lb(
            self, dims_cm: Dict[str, Any], weight_kg: float, dest_country: str
        ) -> Decimal:
            length_in = dims_cm["length"] / 2.54
            width_in = dims_cm["width"] / 2.54
            height_in = dims_cm["height"] / 2.54

            logger.info(f"UPS: _billable_weight_lb dims_in=({length_in}, {width_in}, {height_in})")

            actual_lb = self._kg_to_lb(weight_kg)
            logger.info(f"UPS: _billable_weight_lb actual_lb={actual_lb}")


            # choose DIM divisor
            try:
                divisor = float(self._get("dim_divisor", "139") or "139")
            except Exception:
                divisor = 139.0

            dim_lb = (length_in * width_in * height_in) / divisor
            billed = max(actual_lb, dim_lb)
            billed = self._round_up(max(actual_lb, dim_lb), 0)
            if billed > self.MAX_WEIGHT_LB:
                billed = self.MAX_WEIGHT_LB

            logger.info(
        f"UPS DIM calc: L={length_in:.1f}in W={width_in:.1f}in H={height_in:.1f}in "
        f"actual={actual_lb:.1f}lb dim={dim_lb:.1f}lb divisor={divisor} -> billable={int(billed)}lb"
    )

            return Decimal(str(int(billed)))

    # ----------------- UPS Rate (DAPI) -----------------
    def _ups_rate_request(
        self,
        checkout,
        address,
        packaging_code: str,
        dims_cm: Dict[str, Any],
        total_weight_kg: float,
    ) -> List[Dict[str, Any]]:
        logger.info(f"UPS: _ups_rate_request total_weight_kg={total_weight_kg}")

        token = self._ups_token()

        if not token:

            logger.error("UPS: missing OAuth token")

            return []

        env = self._get("ups_environment", "production").lower()

        base = (
            "https://onlinetools.ups.com"
            if env == "production"
            else "https://wwwcie.ups.com"
        )

        url = f"{base}/api/rating/v2403/shop"  # UPS Rating API; RequestOption 'Shop' returns all services :contentReference[oaicite:3]{index=3}

        shipper = {
            "Name": "Shipper",
            "ShipperNumber": self._get("account_number"),
            "Address": {
                "PostalCode": self._get("origin_postal_code"),
                "CountryCode": self._get("origin_country_code", "US"),
                **(
                    {"City": self._get("origin_city")}
                    if self._get("origin_city")
                    else {}
                ),
                **(
                    {"StateProvinceCode": self._get("origin_state")}
                    if self._get("origin_state")
                    else {}
                ),
            },
        }

        recipient = {
            "Address": {
                "PostalCode": address.postal_code,
                "CountryCode": address.country.code,
                **({"City": address.city} if address.city else {}),
                **(
                    {"StateProvinceCode": address.country_area}
                    if address.country_area
                    else {}
                ),
                "ResidentialAddressIndicator": (
                    True
                    if str(self._get("use_residential", "true")).lower() == "true"
                    else False
                ),
            }
        }

        actual_lb = max(1, int(ceil(self._kg_to_lb(total_weight_kg))))


        
        logger.info(f"UPS: _ups_rate_request actual_lb={actual_lb}")


        pkg = {
            "PackagingType": {
                # For UPS custom: use "02" (Package). For branded, you can map box codes to PackagingType codes if needed.
                "Code": "02" if packaging_code == "YOUR_PACKAGING" else "02"
            },
            "Dimensions": {
                "UnitOfMeasurement": {"Code": "IN"},
                "Length": str(self._round_up(dims_cm["length"] / 2.54, 0)),
                "Width": str(self._round_up(dims_cm["width"] / 2.54, 0)),
                "Height": str(self._round_up(dims_cm["height"] / 2.54, 0)),
            },
            "PackageWeight": {
                "UnitOfMeasurement": {"Code": "LBS"},
                "Weight": str(actual_lb),
            },
        }

        shipment = {
            "Shipper": shipper,
            "ShipTo": recipient,
            "ShipFrom": shipper,  # if different warehouse, split config
            "Service": {
                "Code": "03"
            },  # Placeholder; UPS ignores when RequestOption=Shop
            "Package": [pkg],
            # "PaymentDetails": {
            #     "ShipmentCharge": [
            #         {
            #             "Type": "01",  # 01 = Transportation
            #             "BillShipper": {
            #                 "AccountNumber": self._get("account_number")
            #             }
            #         }
            #     ]
            # },
            "ShipmentRatingOptions": {
                "NegotiatedRatesIndicator": "Y"
                # "RateChartIndicator": "Y"
            },
            "DeliveryTimeInformation": {
                "PackageBillType": "03"
            },  # Bill receiver? adjust as needed
        }

        # Optional: Saturday Delivery request

        if str(self._get("use_saturday_delivery", "false")).lower() == "true":

            shipment.setdefault("ShipmentServiceOptions", {})[
                "SaturdayDeliveryIndicator"
            ] = "1"

        payload = {
            "RateRequest": {
                "Request": {
                    "RequestOption": "Shop",
                    "TransactionReference": {"CustomerContext": "Saleor UPS Rate Shop"},
                },
                "Shipment": shipment,
            }
        }

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        try:

            logger.info(
                f"UPS Rate Request: {json.dumps(payload, default=str)[:4000]}..."
            )

            resp = requests.post(url, headers=headers, json=payload, timeout=45)

            resp.raise_for_status()

            data = resp.json()

            # Parse rates

            rated = data.get("RateResponse", {}).get("RatedShipment", [])

            methods = []

            for r in rated:

                svc = r.get("Service", {})

                code = svc.get("Code", "")

                name = svc.get("Description") or self.UPS_SERVICE_NAMES.get(
                    code, f"UPS {code}"
                )

                # totals

                total = r.get("TotalCharges", {})

                amount = Decimal(str(total.get("MonetaryValue", "0")))

                currency = total.get("CurrencyCode", "USD")

                # extras for logs/UI

                billing_weight = r.get("BillingWeight", {}).get("Weight")

                trans = r.get("TransportationCharges", {}).get("MonetaryValue")

                svc_opts = r.get("ServiceOptionsCharges", {}).get("MonetaryValue")

                delivery = r.get("GuaranteedDelivery", {})

                alerts = [
                    a.get("Description")
                    for a in r.get("RatedShipmentAlert", [])
                    if a.get("Description")
                ]

                # itemized surcharges (per package)

                items = []

                for p in r.get("RatedPackage", []):

                    for ch in p.get("ItemizedCharges", []) or []:

                        items.append(
                            {
                                "code": ch.get("Code"),
                                "amount": ch.get("MonetaryValue"),
                                "ccy": ch.get("CurrencyCode"),
                            }
                        )

                logger.info(
                    f"UPS {code} {name}: total={amount} {currency}, "
                    f"bill_wt={billing_weight} lb, transport={trans}, svc_opts={svc_opts}, "
                    f"eta={delivery}, alerts={alerts}, itemized={items}"
                )

                methods.append(
                    {
                        "service_code": code,
                        "service_name": name,
                        "rate": Money(amount, currency),
                    }
                )

            return methods

        except requests.exceptions.RequestException as e:

            logger.error(f"UPS Rate error: {e}")

            if getattr(e, "response", None) is not None:

                try:

                    logger.error(f"UPS Rate error body: {e.response.text[:4000]}")

                except Exception:

                    pass

            return []

        except Exception as e:

            logger.error(f"UPS Rate unexpected error: {e}")

            return []

    # ----------------- Public: Saleor hook -----------------
    def get_shipping_methods_for_checkout(self, checkout, previous_value):
        logger.info("UPSPlugin: get_shipping_methods_for_checkout called")
        address = checkout.shipping_address
        if not address:
            return previous_value or []

        packaging_code, dims_cm, total_weight_kg = self._choose_packaging(checkout)
        rates = self._ups_rate_request(checkout, address, packaging_code, dims_cm, total_weight_kg)

        ups_methods: List[ShippingMethodData] = []
        for r in rates:
            external_id = graphene.Node.to_global_id("app", f"{self.PLUGIN_ID}:{r['service_code']}")
            ups_methods.append(
                ShippingMethodData(
                    id=external_id,
                    name=r["service_name"],
                    price=r["rate"],
                )
            )

        # cache a short-lived snapshot for later shipping (optional but useful)
        try:
            # try getting checkout token if available
            token = getattr(checkout, "token", None)
            snapshot = {
                "carrier": "UPS",
                "packaging_type": packaging_code,
                "dims_cm": dims_cm,
                "total_weight_kg": float(total_weight_kg),
                "rates_by_service": {
                    r["service_code"]: {
                        "service_name": r["service_name"],
                        "amount": str(r["rate"].amount),
                        "currency": str(r["rate"].currency),
                    }
                    for r in rates
                },
                "checkout_id": str(getattr(checkout, "id", "")),
                "checkout_token": str(token or ""),
            }
            if token:
                cache.set(f"ups_rates:{token}", snapshot, timeout=15 * 60)
            # also persist on checkout private metadata if available
            if hasattr(checkout, "store_value_in_private_metadata"):
                checkout.store_value_in_private_metadata(items=[(self.SNAPSHOT_META_KEY, json.dumps(snapshot))])
                checkout.save(update_fields=["private_metadata"])
        except Exception as e:
            logger.warning(f"UPS snapshot capture failed: {e}")

        if not ups_methods:
            logger.info("UPS: no services returned")
        return (previous_value or []) + ups_methods

    # ----------------- Shipment creation -----------------
    def _is_sandbox(self) -> bool:
        return str(self._get("ups_environment", "production")).lower() != "production"

    def _shipper_conf(self) -> Dict[str, Any]:
        def val(name, default=""):
            v = self._get(name, default)
            return ("" if v is None else str(v)).strip()

        shipper = {
            "Name": val("shipper_person_name") or val("shipper_company_name") or "Shipper",
            "ShipperNumber": val("account_number"),
            "Address": {
                "AddressLine": [x for x in [val("origin_street1"), val("origin_street2")] if x],
                "City": val("origin_city"),
                "StateProvinceCode": val("origin_state"),
                "PostalCode": val("origin_postal_code"),
                "CountryCode": val("origin_country_code") or "US",
            },
        }

        if self._is_sandbox():
            if not shipper["Address"]["AddressLine"]:
                shipper["Address"]["AddressLine"] = ["123 Test St"]
            if not shipper["Address"]["City"]:
                shipper["Address"]["City"] = "SAN DIEGO"
            if not shipper["Address"]["StateProvinceCode"]:
                shipper["Address"]["StateProvinceCode"] = "CA"
            if not shipper["Address"]["PostalCode"]:
                shipper["Address"]["PostalCode"] = "92108"
            if not shipper["Address"]["CountryCode"]:
                shipper["Address"]["CountryCode"] = "US"
            if not shipper["Name"]:
                shipper["Name"] = "Sandbox Shipper"
        return shipper

    def _recipient_from_order(self, order) -> Dict[str, Any]:
        to = order.shipping_address
        addr_lines = [x for x in [to.street_address_1, to.street_address_2] if x]
        return {
            "Name": f"{(to.first_name or '').strip()} {(to.last_name or '').strip()}".strip() or (getattr(order, "user_email", "") or "Recipient"),
            "Address": {
                "AddressLine": addr_lines[:3] or ["."],
                "City": to.city,
                "StateProvinceCode": to.country_area or "",
                "PostalCode": to.postal_code,
                "CountryCode": to.country.code,
                "ResidentialAddressIndicator": True,
            },
        }

    def _parse_service_from_method_id(self, method_id: str) -> str:
        try:
            _type, raw = graphene.Node.from_global_id(method_id)
            method_id = raw
        except Exception:
            pass
        return method_id.split(":", 1)[-1]

    def create_shipment(
        self,
        order,
        selected_method_id: str,
        label_format: str = "PNG",
        snapshot_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        service_code = self._parse_service_from_method_id(selected_method_id)

        # Load snapshot from order.private_metadata, else from cache via checkout_token if you stored it
        snap = snapshot_override
        if not snap and hasattr(order, "get_private_metadata"):
            try:
                raw = order.get_private_metadata().get(self.SNAPSHOT_META_KEY)
                if raw:
                    snap = json.loads(raw)
            except Exception:
                pass
        if not snap:
            # Optional: try cache by token in order.metadata
            try:
                token = None
                if hasattr(order, "get_metadata"):
                    token = order.get_metadata().get("checkout_token")
                if token:
                    snap = cache.get(f"ups_rates:{token}")
            except Exception:
                pass

        if not snap:
            raise RuntimeError("UPS rate snapshot not found on order; cannot create shipment.")

        dims_cm = snap.get("dims_cm")
        total_weight_kg = float(snap.get("total_weight_kg", 0.1))

        return self._ups_ship(order, service_code, dims_cm, total_weight_kg, label_format)

    def _ups_ship(
        self,
        order,
        service_code: str,
        dims_cm: Optional[Dict[str, Any]],
        total_weight_kg: float,
        label_format: str = "PNG",
    ) -> Dict[str, Any]:
        token = self._ups_token()
        if not token:
            raise RuntimeError("UPS OAuth token unavailable")

        env = str(self._get("ups_environment", "production")).lower()
        base = "https://onlinetools.ups.com" if env == "production" else "https://wwwcie.ups.com"
        url = f"{base}/api/shipments/v2403/ship"

        shipper = self._shipper_conf()
        recipient = self._recipient_from_order(order)

        def kg_to_lb(kg: float) -> str:
            return str(max(0.1, round(kg * 2.2046226218, 1)))

        pkg_dims = None
        if dims_cm and all(dims_cm.get(k) for k in ("length", "width", "height")):
            from math import ceil
            pkg_dims = {
                "UnitOfMeasurement": {"Code": "IN"},
                "Length": str(int(ceil(dims_cm["length"] / 2.54))),
                "Width": str(int(ceil(dims_cm["width"] / 2.54))),
                "Height": str(int(ceil(dims_cm["height"] / 2.54))),
            }

        fmt = label_format.upper()
        if fmt not in {"PNG", "GIF", "ZPL", "EPL", "SPL"}:
            fmt = "PNG"

        label_spec = {
            "LabelImageFormat": {"Code": fmt},
            "LabelStockSize": {"Width": "4", "Height": "6"},
        }

        acct = self._get("account_number")
        if not acct:
            raise RuntimeError("UPS account_number (ShipperNumber) is required for label creation.")

        shipment = {
            "Shipment": {
                "Shipper": shipper,
                "ShipTo": recipient,
                "ShipFrom": shipper,
                "Service": {"Code": service_code},
                "PaymentInformation": {
                    "ShipmentCharge": {
                        "Type": "01",
                        "BillShipper": {"AccountNumber": acct},
                    }
                },
                "Package": [{
                    "Packaging": {"Code": "02"},
                    **({"Dimensions": pkg_dims} if pkg_dims else {}),
                    "PackageWeight": {
                        "UnitOfMeasurement": {"Code": "LBS"},
                        "Weight": kg_to_lb(total_weight_kg),
                    },
                }],
            },
            "LabelSpecification": label_spec,
        }

        payload = {"ShipmentRequest": shipment}
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "transId": uuid.uuid4().hex,
            "transactionSrc": "Saleor UPS Plugin",
        }

        logger.info(f"UPS Ship Request: {json.dumps(payload)[:4000]}...")
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError:
            logger.error(f"UPS Ship error body: {resp.text[:4000]}")
            raise

        data = resp.json()
        sr = (data.get("ShipmentResponse") or {}).get("ShipmentResults") or {}
        shipment_id = sr.get("ShipmentIdentificationNumber")

        labels = []
        tracking_numbers = []

        pkgs = sr.get("PackageResults") or []
        if isinstance(pkgs, dict):
            pkgs = [pkgs]
        for p in pkgs:
            tn = p.get("TrackingNumber")
            if tn:
                tracking_numbers.append(tn)
            lbl = (((p.get("ShippingLabel") or {}).get("GraphicImage")) or
                   ((p.get("LabelImage") or {}).get("Image")))
            if lbl:
                try:
                    labels.append({"tracking": tn, "bytes": base64.b64decode(lbl), "format": fmt})
                except Exception:
                    pass

        logger.info(f"UPS Ship OK: id={shipment_id}, tracks={tracking_numbers}")
        return {"shipment_id": shipment_id, "tracking_numbers": tracking_numbers, "labels": labels}

    # ----------------- Event helpers & hooks -----------------
    def _get_selected_method_id_from_order(self, order) -> Optional[str]:
        sel = None
        try:
            if hasattr(order, "get_metadata"):
                sel = (order.get_metadata() or {}).get("selected_shipping_method_id") or sel
            if hasattr(order, "get_private_metadata"):
                sel = (order.get_private_metadata() or {}).get("selected_shipping_method_id") or sel
        except Exception:
            pass
        return sel

    def _owns_method_id(self, method_id: Optional[str]) -> bool:
        if not method_id:
            return False
        prefix = f"{self.PLUGIN_ID}:"
        return method_id.startswith(prefix)

    def order_fully_paid(self, order, previous_value, **kwargs):
        """
        Buy the label once the order is fully paid. Only act if this plugin owns
        the selected shipping method.
        """
        logger.info("UPSPlugin: order_fully_paid called")
        try:
            selected_method_id = self._get_selected_method_id_from_order(order)
            if not self._owns_method_id(selected_method_id):
                logger.info("UPSPlugin: order_fully_paid skipping, not our method")
                return previous_value

            result = self.create_shipment(order, selected_method_id, label_format="PNG")

            if hasattr(order, "store_value_in_private_metadata"):
                order.store_value_in_private_metadata(items=[
                    (f"{self.PLUGIN_ID}.last_shipment_result", json.dumps(result))
                ])
                order.save(update_fields=["private_metadata"])

            logger.info("%s: shipment created for order %s -> %s", self.PLUGIN_NAME, order.id, result)
        except Exception as e:
            logger.exception("%s: order_fully_paid shipment error on order %s: %s",
                             self.PLUGIN_NAME, order.id, e)
        return previous_value

    def order_created(self, order, previous_value, **kwargs):
        """
        Optional: copy the cached checkout snapshot into order.private_metadata so
        create_shipment() can find it later. Safe to keep; accepts **kwargs.
        """
        try:
            # If already present, do nothing
            if hasattr(order, "get_private_metadata"):
                if (order.get_private_metadata() or {}).get(self.SNAPSHOT_META_KEY):
                    return previous_value

            # Try fetch from cache via checkout_token on order.metadata
            token = None
            if hasattr(order, "get_metadata"):
                token = (order.get_metadata() or {}).get("checkout_token")
            snap = cache.get(f"ups_rates:{token}") if token else None

            if snap and hasattr(order, "store_value_in_private_metadata"):
                order.store_value_in_private_metadata(items=[(self.SNAPSHOT_META_KEY, json.dumps(snap))])
                order.save(update_fields=["private_metadata"])
        except Exception as e:
            logger.warning(f"UPS: order_created snapshot persist failed: {e}")
        return previous_value
