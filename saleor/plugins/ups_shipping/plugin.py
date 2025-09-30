# plugins/ups_shipping/plugin.py
import base64
import json
import logging
import uuid
from decimal import Decimal
from typing import Dict, List, Optional, Any, Tuple
from collections import defaultdict
from decimal import Decimal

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
        # Origin data will be extracted from warehouse automatically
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
        # Shipping Calculation
        {
            "name": "base_charges",
            "value": "0",
            "type": ConfigurationTypeField.STRING,
            "help_text": "Base charge added to every order using this shipping method",
            "label": "Base Charges",
        },
        {
            "name": "required_subtotal",
            "value": "0",
            "type": ConfigurationTypeField.STRING,
            "help_text": "Minimum cart subtotal required to show this shipping method",
            "label": "Required Subtotal",
        },
        {
            "name": "percentage_charge",
            "value": "0",
            "type": ConfigurationTypeField.STRING,
            "help_text": "Percentage of order subtotal to add to shipping cost",
            "label": "Percentage Charge",
        },
        {
            "name": "minimum_charge",
            "value": "0",
            "type": ConfigurationTypeField.STRING,
            "help_text": "Minimum shipping charge for any order using this method",
            "label": "Minimum Charge",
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
        # Origin data extracted from warehouse automatically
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
        "base_charges": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "Base charge added to every order using this shipping method",
            "label": "Base Charges",
        },
        "required_subtotal": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "Minimum cart subtotal required to show this shipping method",
            "label": "Required Subtotal",
        },
        "percentage_charge": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "Percentage of order subtotal to add to shipping cost",
            "label": "Percentage Charge",
        },
        "minimum_charge": {
            "type": ConfigurationTypeField.STRING,
            "help_text": "Minimum shipping charge for any order using this method",
            "label": "Minimum Charge",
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

    def _get_cache_key(self, checkout_or_order):
        """Get cache key using checkout token"""
        if hasattr(checkout_or_order, 'token'):
            return f"ups_snapshot_{checkout_or_order.token}"
        elif hasattr(checkout_or_order, 'checkout_token'):
            return f"ups_snapshot_{checkout_or_order.checkout_token}"
        return None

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
        required = ["client_id", "client_secret", "account_number"]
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
            return code, {
                "length": int(self._round_up(dims_cm["length_cm"])),
                "width": int(self._round_up(dims_cm["width_cm"])),
                "height": int(self._round_up(dims_cm["height_cm"])),
                "units": "CM",
            }, total_weight_kg

        dims = self._fallback_your_packaging(items)
        return "YOUR_PACKAGING", dims, total_weight_kg

    # ----------------- DIM weight & billable -----------------
    def _billable_weight_lb(
            self, dims_cm: Dict[str, Any], weight_kg: float, dest_country: str
        ) -> Decimal:
            length_in = dims_cm["length"] / 2.54
            width_in = dims_cm["width"] / 2.54
            height_in = dims_cm["height"] / 2.54


            actual_lb = self._kg_to_lb(weight_kg)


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


            return Decimal(str(int(billed)))

    # ----------------- UPS Rate (DAPI) -----------------
    def _ups_rate_request(
        self,
        address,
        packaging_code: str,
        dims_cm: Dict[str, Any],
        total_weight_kg: float,
        checkout,
        warehouse=None,
    ) -> List[Dict[str, Any]]:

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

        url = f"{base}/api/rating/v2409/shop"  # UPS Rating API; RequestOption 'Shop' returns all services :contentReference[oaicite:3]{index=3}

        shipper_from_warehouse = self._get_shipper_from_warehouse(checkout, warehouse)
        if shipper_from_warehouse:
            logger.debug("Using warehouse information for UPS rate request")
            shipper = shipper_from_warehouse
        else:
            logger.error("No warehouse information found for UPS rate request")
            raise RuntimeError("UPS rate request requires warehouse address information. Please ensure the checkout has proper warehouse allocation.")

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
            "PaymentDetails": {
                "ShipmentCharge": [
                    {
                        "Type": "01",  # 01 = Transportation
                        "BillShipper": {
                            "AccountNumber": self._get("account_number")
                        }
                    }
                ]
            },
            "ShipmentRatingOptions": {
                "NegotiatedRatesIndicator": "Y"
                # "RateChartIndicator": "Y"
            },
            "DeliveryTimeInformation": {
                "PackageBillType": "03"
            }, 
        }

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


            resp = requests.post(url, headers=headers, json=payload, timeout=45)
            resp.raise_for_status()
            data = resp.json()
            rated = data.get("RateResponse", {}).get("RatedShipment", [])
            methods = []
            for r in rated:
                svc = r.get("Service", {})
                code = svc.get("Code", "")
                name = svc.get("Description") or self.UPS_SERVICE_NAMES.get(
                    code, f"UPS {code}"
                )

                total = r.get("TotalCharges", {})
                amount = Decimal(str(total.get("MonetaryValue", "0")))
                currency = total.get("CurrencyCode", "USD")
                billing_weight = r.get("BillingWeight", {}).get("Weight")
                trans = r.get("TransportationCharges", {}).get("MonetaryValue")
                svc_opts = r.get("ServiceOptionsCharges", {}).get("MonetaryValue")
                delivery = r.get("GuaranteedDelivery", {})
                alerts = [
                    a.get("Description")
                    for a in r.get("RatedShipmentAlert", [])
                    if a.get("Description")
                ]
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

                # Apply shipping calculation adjustments
                if checkout:
                    subtotal = checkout.subtotal.gross.amount
                    base_charge = Decimal(self._get("base_charges", "0") or "0")
                    percentage_charge = Decimal(self._get("percentage_charge", "0") or "0")
                    minimum_charge = Decimal(self._get("minimum_charge", "0") or "0")

                    # Formula: max(base_charge + ups_rate + (subtotal × percentage_charge/100), minimum_charge)
                    adjusted_amount = base_charge + amount + (subtotal * percentage_charge / 100)
                    final_amount = max(adjusted_amount, minimum_charge)
                    amount = final_amount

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
        logger.debug(f"UPS: get_shipping_methods_for_checkout called for checkout {getattr(checkout, 'token', 'unknown')}")
        address = checkout.shipping_address
        if not address:
            logger.debug("UPS: No shipping address found, returning previous value")
            return previous_value or []

        # Check required subtotal condition
        required_subtotal = Decimal(self._get("required_subtotal", "0") or "0")
        checkout_subtotal = checkout.subtotal.gross.amount
        if checkout_subtotal < required_subtotal:
            logger.debug(f"UPS: Checkout subtotal {checkout_subtotal} is less than required {required_subtotal}, skipping UPS methods")
            return previous_value or []

        # Try multi-warehouse allocation first
        warehouse_allocations = self._predict_multi_warehouse_allocation(checkout)
        logger.debug(f"UPS: Warehouse allocation prediction returned {len(warehouse_allocations)} warehouses")

        if not warehouse_allocations:
            # Fallback to single-warehouse logic
            logger.info("UPS: No warehouse allocations found, falling back to single-warehouse logic")
            return self._get_single_warehouse_shipping_methods(checkout, previous_value)

        # Optimize: If only one warehouse is involved, use single-warehouse logic for efficiency
        if len(warehouse_allocations) == 1:
            warehouse_id = list(warehouse_allocations.keys())[0]
            logger.info(f"UPS: Only one warehouse involved ({warehouse_id}), using optimized single-warehouse logic")
            return self._get_single_warehouse_shipping_methods(checkout, previous_value)

        if len(warehouse_allocations) > 1:
            # Multi-warehouse scenario
            logger.info(f"UPS: Multi-warehouse checkout detected: {len(warehouse_allocations)} warehouses")
            for wh_id in warehouse_allocations.keys():
                logger.debug(f"UPS: Multi-warehouse checkout includes warehouse {wh_id}")

            logger.debug(f"UPS: Grouping items for {len(warehouse_allocations)} warehouses")
            warehouse_groups = self._group_items_by_warehouse(warehouse_allocations)
            logger.debug(f"UPS: Getting rates for {len(warehouse_groups)} warehouse groups")
            rates_by_warehouse = self._get_rates_for_warehouse_groups(checkout, warehouse_groups)
            logger.debug(f"UPS: Aggregating rates from {len(rates_by_warehouse)} warehouses")
            aggregated_rates = self._aggregate_rates_by_service(rates_by_warehouse)
            logger.info(f"UPS: Multi-warehouse scenario resulted in {len(aggregated_rates)} aggregated services")

            ups_methods: List[ShippingMethodData] = []
            for r in aggregated_rates:
                external_id = graphene.Node.to_global_id("app", f"{self.PLUGIN_ID}:{r['service_code']}")
                ups_methods.append(
                    ShippingMethodData(
                        id=external_id,
                        name=r["service_name"],
                        price=r["rate"],
                    )
                )

            # Cache multi-warehouse snapshot
            try:
                cache_key = self._get_cache_key(checkout)
                if cache_key:
                    snapshot = {
                        "type": "multi_warehouse",
                        "warehouse_groups": warehouse_groups,
                        "rates_by_warehouse": rates_by_warehouse,
                        "aggregated_rates": {
                            r['service_code']: {
                                'service_name': r['service_name'],
                                'total_cost': float(r['rate'].amount),
                                'currency': r['rate'].currency,
                                'warehouse_breakdown': r['warehouse_breakdown']
                            } for r in aggregated_rates
                        }
                    }
                    cache.set(cache_key, snapshot, timeout=15 * 60)
            except Exception as e:
                logger.warning(f"UPS multi-warehouse snapshot capture failed: {e}")

            return (previous_value or []) + ups_methods

        else:
            # Single warehouse or fallback scenario
            return self._get_single_warehouse_shipping_methods(checkout, previous_value)

    def _get_single_warehouse_shipping_methods(self, checkout, previous_value):
        """Single warehouse or fallback scenario"""
        address = checkout.shipping_address
        if not address:
            return previous_value or []

        logger.info(f"UPS: Single warehouse or fallback scenario")
        packaging_code, dims_cm, total_weight_kg = self._choose_packaging(checkout)
        rates = self._ups_rate_request(address, packaging_code, dims_cm, total_weight_kg, checkout)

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

        # Cache single warehouse snapshot
        try:
            cache_key = self._get_cache_key(checkout)
            if cache_key:
                snapshot = {
                    "type": "single_warehouse",
                    "packaging_type": packaging_code,
                    "dims_cm": dims_cm,
                    "total_weight_kg": float(total_weight_kg),
                }
                cache.set(cache_key, snapshot, timeout=15 * 60)
        except Exception as e:
            logger.warning(f"UPS single warehouse snapshot capture failed: {e}")

        return (previous_value or []) + ups_methods

    # ----------------- Shipment creation -----------------
    def _is_sandbox(self) -> bool:
        return str(self._get("ups_environment", "production")).lower() != "production"

    def _shipper_conf(self, order=None) -> Dict[str, Any]:
        # Try to get shipper from warehouse first
        if order:
            shipper_from_warehouse = self._get_shipper_from_warehouse(order)
            if shipper_from_warehouse:
                logger.debug("Using warehouse information for UPS ship request")
                return shipper_from_warehouse

        # If no warehouse data available, raise an error - no hardcoded fallbacks
        logger.error("No warehouse information found for UPS shipment - cannot create shipper configuration")
        raise RuntimeError("UPS shipping requires warehouse address information. Please ensure the order has proper warehouse allocation.")

    def _recipient_from_order(self, order) -> Dict[str, Any]:
        to = order.shipping_address
        addr_lines = [x for x in [to.street_address_1, to.street_address_2] if x]
        phoneNumber = str(to.phone or "").replace("+", "") if to.phone else "0000000000"
        return {
            "Name": f"{(to.first_name or '').strip()} {(to.last_name or '').strip()}".strip() or (getattr(order, "user_email", "") or "Recipient"),
            "Address": {
            "AddressLine": addr_lines[:3] if addr_lines else ["."],
            "City": to.city,
            "StateProvinceCode": to.country_area or "",
            "PostalCode": to.postal_code,
            "CountryCode": to.country.code,
            "ResidentialAddressIndicator": True,
            },
            "Phone": {
            "Number": phoneNumber,
            }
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

        # Load snapshot from cache using checkout token
        snap = snapshot_override
        if not snap:
            cache_key = self._get_cache_key(order)
            if cache_key:
                snap = cache.get(cache_key)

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
        warehouse=None,
    ) -> Dict[str, Any]:
        token = self._ups_token()
        if not token:
            raise RuntimeError("UPS OAuth token unavailable")

        env = str(self._get("ups_environment", "production")).lower()
        base = "https://onlinetools.ups.com" if env == "production" else "https://wwwcie.ups.com"
        url = f"{base}/api/shipments/v2409/ship"

        logger.debug(f"UPS: Using default warehouse allocation logic for order {order.id} shipment")
        shipper = self._get_shipper_from_warehouse(order) or self._shipper_conf(order)
        recipient = self._recipient_from_order(order)

        if "Phone" in shipper and isinstance(shipper["Phone"], str):
            shipper["Phone"] = {"Number": shipper["Phone"].replace("+", "")}
        if "Phone" in recipient and isinstance(recipient["Phone"], str):
            recipient["Phone"] = {"Number": recipient["Phone"].replace("+", "")}

        shipper.setdefault("AttentionName", shipper.get("Name", "Shipper Contact"))
        recipient.setdefault("AttentionName", recipient.get("Name", "Recipient Contact"))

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

        label_spec = {"LabelImageFormat": {"Code": fmt}}

        acct = self._get("account_number")
        if not acct:
            raise RuntimeError("UPS account_number (ShipperNumber) is required for label creation.")

        shipment = {
            "ShipmentRequest": {
            "Shipment": {
                "Description": "Order shipment",
                "Shipper": shipper,
                "ShipTo": {
                    **recipient,
                    "Address": {
                        **recipient["Address"],
                        "Residential": " "
                    }
                },
                "ShipFrom": shipper,
                "Service": {
                    "Code": service_code,
                    "Description": "UPS Ground" if service_code == "03" else "Custom Service"
                },
                "PaymentInformation": {
                    "ShipmentCharge": {
                        "Type": "01",
                        "BillShipper": {"AccountNumber": acct},
                    }
                },
                "Package": 
                    {
                        "Description": "Shipment Package",
                        "Packaging": {
                            "Code": "02",
                            "Description": "Customer Supplied Package"
                        },
                        **({"Dimensions": pkg_dims} if pkg_dims else {}),
                        "PackageWeight": {
                            "UnitOfMeasurement": {"Code": "LBS", "Description": "Pounds"},
                            "Weight": kg_to_lb(total_weight_kg),
                        },
                    }
                },
            "LabelSpecification": label_spec,
        }
        }

        payload = shipment

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "transId": uuid.uuid4().hex,
            "transactionSrc": "Saleor UPS Plugin",
            "X-UPS-API-Feature": "validate",
        }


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

        return {"shipment_id": shipment_id, "tracking_numbers": tracking_numbers, "labels": labels}



    # ----------------- Event helpers & hooks -----------------
    def _get_selected_method_id_from_order(self, order) -> Optional[str]:
        """Get shipping method identifier from order - try method ID first, then fall back to shipping method name"""
        sel = None
        try:
            # First try to get from metadata (traditional approach)
            if hasattr(order, "get_metadata"):
                sel = (order.get_metadata() or {}).get("selected_shipping_method_id") or sel
            if hasattr(order, "get_private_metadata"):
                sel = (order.get_private_metadata() or {}).get("selected_shipping_method_id") or sel

            # If no method ID found, try to use shipping_method_name from order
            if not sel and hasattr(order, 'shipping_method_name') and order.shipping_method_name:
                logger.debug(f"No method ID found, attempting to derive from shipping_method_name: {order.shipping_method_name}")
                # Convert shipping method name to UPS service type
                ups_service = self._map_shipping_name_to_ups_service(order.shipping_method_name)
                if ups_service:
                    sel = f"{self.PLUGIN_ID}:{ups_service}"
                    logger.debug(f"Mapped shipping method name '{order.shipping_method_name}' to service ID: {sel}")

        except Exception as e:
            logger.error(f"Error getting selected method ID from order: {e}")

        return sel

    def _map_shipping_name_to_ups_service(self, shipping_name: str) -> Optional[str]:
        """Map shipping method name to UPS service type by normalizing the name"""
        if not shipping_name:
            return None

        # Check if this is a UPS shipping method first
        if not self._is_ups_shipping_method(shipping_name.upper()):
            return None

        # Normalize the shipping method name to UPS service type format
        return self._normalize_shipping_name_to_service_type(shipping_name)

    def _normalize_shipping_name_to_service_type(self, shipping_name: str) -> str:
        """Normalize shipping method name to UPS service type format"""
        import re

        # Remove trademark symbols (®, ™, ©) and other special characters
        normalized = re.sub(r'[®™©]', '', shipping_name)

        # Remove other special characters but keep spaces, letters, numbers
        normalized = re.sub(r'[^\w\s]', '', normalized)

        # Replace multiple spaces with single space and strip
        normalized = re.sub(r'\s+', ' ', normalized).strip()

        # Convert to uppercase and replace spaces with underscores
        normalized = normalized.upper().replace(' ', '_')

        # Clean up multiple underscores and remove leading/trailing underscores
        normalized = re.sub(r'_+', '_', normalized)
        normalized = normalized.strip('_')

        logger.debug(f"Normalized shipping name: '{shipping_name}' -> '{normalized}'")

        # Map common UPS service names to service codes
        name_to_code_map = {
            'UPS_NEXT_DAY_AIR': '01',
            'UPS_2ND_DAY_AIR': '02',
            'UPS_GROUND': '03',
            'UPS_3_DAY_SELECT': '12',
            'UPS_NEXT_DAY_AIR_SAVER': '13',
            'UPS_NEXT_DAY_AIR_EARLY': '14',
            'UPS_WORLDWIDE_EXPRESS_PLUS': '54',
            'UPS_WORLDWIDE_SAVER': '65',
            'UPS_WORLDWIDE_EXPRESS': '07',
            'UPS_WORLDWIDE_EXPEDITED': '08',
            'UPS_STANDARD': '11',
            'UPS_2ND_DAY_AIR_AM': '59',
            # Additional variations
            'NEXT_DAY_AIR': '01',
            '2ND_DAY_AIR': '02',
            'GROUND': '03',
            '3_DAY_SELECT': '12',
            'NEXT_DAY_AIR_SAVER': '13',
            'NEXT_DAY_AIR_EARLY': '14',
            'WORLDWIDE_EXPRESS_PLUS': '54',
            'WORLDWIDE_SAVER': '65',
            'WORLDWIDE_EXPRESS': '07',
            'WORLDWIDE_EXPEDITED': '08',
            'STANDARD': '11',
            '2ND_DAY_AIR_AM': '59',
        }

        service_code = name_to_code_map.get(normalized)
        if service_code:
            logger.debug(f"Mapped UPS service name '{normalized}' to code: {service_code}")
            return service_code

        # If no exact match, try partial matching
        for name_pattern, code in name_to_code_map.items():
            if name_pattern in normalized:
                logger.debug(f"Partial match: '{normalized}' contains '{name_pattern}', mapped to code: {code}")
                return code

        logger.warning(f"Could not map UPS shipping name '{shipping_name}' to service code")
        return None

    def _is_ups_shipping_method(self, shipping_name_upper: str) -> bool:
        """Check if the shipping method name indicates it's a UPS method"""
        ups_indicators = [
            'UPS',
        ]

        # Check if any UPS indicators are in the name
        for indicator in ups_indicators:
            if indicator in shipping_name_upper:
                return True

        # Check for specific UPS service names that might not have "UPS" prefix
        ups_service_names = [
            'NEXT DAY AIR',
            '2ND DAY AIR',
            'GROUND',
            '3 DAY SELECT',
            'WORLDWIDE EXPRESS',
            'WORLDWIDE SAVER',
            'WORLDWIDE EXPEDITED',
        ]

        for service_name in ups_service_names:
            if service_name in shipping_name_upper:
                # Additional check to make sure it's not FedEx (e.g., "FEDEX GROUND" should return False)
                if 'FEDEX' not in shipping_name_upper and 'FDX' not in shipping_name_upper and 'USPS' not in shipping_name_upper:
                    return True

        return False

    def _owns_method_id(self, method_id: Optional[str]) -> bool:
        if not method_id:
            return False
        prefix = f"{self.PLUGIN_ID}:"
        return method_id.startswith(prefix)

    def order_fully_paid(self, order, previous_value, **kwargs):
        """
        Buy the label once the order is fully paid. Only act if this plugin owns
        the selected shipping method. Supports both single and multi-warehouse orders.
        """
        logger.debug("%s: order_fully_paid called for order %s", self.PLUGIN_NAME, order.id)
        try:
            # Check if this order should be handled by UPS
            if not self._should_handle_order(order):
                logger.debug(f"UPS plugin: Order {order.id} does not use UPS shipping, skipping")
                return previous_value

            selected_method_id = self._get_selected_method_id_from_order(order)
            logger.debug(f"UPS plugin: Found method ID for order {order.id}: {selected_method_id}")

            if not self._owns_method_id(selected_method_id):
                logger.debug(f"UPS plugin: Method ID {selected_method_id} not owned by UPS plugin")
                return previous_value

            if not selected_method_id:
                logger.warning(f"UPS plugin: No method ID found for order {order.id}")
                return previous_value

            # Get cached snapshot to determine if multi-warehouse
            cache_key = self._get_cache_key(order)
            snapshot = None
            if cache_key:
                snapshot = cache.get(cache_key)

            if not snapshot:
                logger.warning(f"UPS plugin: No snapshot found for order {order.id}, falling back to single shipment")
                # Fall back to single shipment creation
                result = self.create_shipment(order, selected_method_id, label_format="PNG")

                if hasattr(order, "store_value_in_private_metadata"):
                    order.store_value_in_private_metadata(items=[
                        (f"{self.PLUGIN_ID}.last_shipment_result", json.dumps(result))
                    ])
                    order.save(update_fields=["private_metadata"])

                tracking_numbers = result.get("tracking_numbers", [])
                if tracking_numbers:
                    self._create_order_fulfillment(order, tracking_numbers[0])
                else:
                    logger.error(f"UPS shipment created for order {order.id} but no tracking number received")

                return previous_value

            snapshot_type = snapshot.get('type', 'single_warehouse')

            if snapshot_type == 'multi_warehouse':
                warehouse_groups = snapshot.get('warehouse_groups', {})
                logger.debug(f"UPS: Found {len(warehouse_groups)} warehouse groups for multi-warehouse order {order.id}")

                # Optimize: If only one warehouse, use single-warehouse logic for efficiency
                if len(warehouse_groups) == 1:
                    warehouse_id = list(warehouse_groups.keys())[0]
                    logger.info(f"UPS: Only one warehouse in multi-warehouse snapshot ({warehouse_id}), using single-warehouse logic for order {order.id}")
                    result = self.create_shipment(order, selected_method_id, label_format="PNG")
                    if result:
                        logger.info(f"UPS single shipment created for order {order.id} with tracking: {result.get('tracking_number', 'N/A')}")
                    return previous_value

                logger.info(f"UPS plugin: Creating multi-warehouse shipments for order {order.id}")

                # Create multiple shipments for different warehouses
                shipment_results = self._create_shipments_for_warehouses(order, selected_method_id, snapshot)

                # Create fulfillments for each warehouse
                if shipment_results:
                    self._create_multi_warehouse_fulfillments(order, shipment_results, warehouse_groups)
                else:
                    logger.error(f"UPS multi-warehouse shipments failed for order {order.id}")

            else:
                # Single warehouse scenario
                logger.info(f"UPS plugin: Creating single shipment for order {order.id} with method {selected_method_id}")
                result = self.create_shipment(order, selected_method_id, label_format="PNG", snapshot_override=snapshot)

                tracking_numbers = result.get("tracking_numbers", [])
                if tracking_numbers:
                    self._create_order_fulfillment(order, tracking_numbers[0])
                else:
                    logger.error(f"UPS shipment created for order {order.id} but no tracking number received")

        except Exception as e:
            logger.exception("%s: order_fully_paid shipment error on order %s: %s",
                             self.PLUGIN_NAME, order.id, e)
        return previous_value

    def _create_order_fulfillment(self, order, tracking_number: str):
        """Create fulfillment for the order with tracking number from UPS shipment"""
        try:
            # Import required classes for fulfillment creation
            from saleor.order.actions import OrderFulfillmentLineInfo, create_fulfillments
            from saleor.plugins.manager import get_plugins_manager
            from saleor.site.models import SiteSettings
            from collections import defaultdict
            from uuid import UUID

            # Build fulfillment line info from order lines and their warehouse allocations
            fulfillment_lines_for_warehouses: defaultdict[UUID, list[OrderFulfillmentLineInfo]] = defaultdict(list)

            for order_line in order.lines.all():
                # Get allocations for this order line to determine which warehouse to fulfill from
                allocations = order_line.allocations.all()
                for allocation in allocations:
                    if allocation.quantity_allocated > 0:
                        warehouse_pk = allocation.stock.warehouse.pk
                        fulfillment_lines_for_warehouses[warehouse_pk].append({
                            "order_line": order_line,
                            "quantity": allocation.quantity_allocated
                        })

            if not fulfillment_lines_for_warehouses:
                logger.error(f"No warehouse allocations found for UPS order {order.id}")
                return

            # Get required objects for fulfillment creation
            manager = get_plugins_manager(allow_replica=False)
            site_settings = SiteSettings.objects.first()

            if not site_settings:
                logger.error(f"No site settings found for UPS order {order.id} fulfillment")
                return

            # Create fulfillments with tracking number
            fulfillments = create_fulfillments(
                user=None,  # System-generated fulfillment
                app=None,   # Plugin-generated fulfillment
                order=order,
                fulfillment_lines_for_warehouses=dict(fulfillment_lines_for_warehouses),
                manager=manager,
                site_settings=site_settings,
                notify_customer=True,
                auto=True,
                auto_approved=True,
                allow_stock_to_be_exceeded=False,
                tracking_number=tracking_number,
            )

        except Exception as e:
            logger.exception(f"Failed to create fulfillment for UPS order {order.id}: {e}")

    def _should_handle_order(self, order) -> bool:
        """Check if this order should be handled by UPS plugin"""
        try:
            # Check shipping method name first
            if hasattr(order, 'shipping_method_name') and order.shipping_method_name:
                if self._is_ups_shipping_method(order.shipping_method_name.upper()):
                    logger.debug(f"Order {order.id} uses UPS shipping method: {order.shipping_method_name}")
                    return True
                else:
                    logger.debug(f"Order {order.id} does not use UPS shipping method: {order.shipping_method_name}")
                    return False

            # Check if we have a method ID that belongs to us
            selected_method_id = self._get_selected_method_id_from_order(order)
            if selected_method_id and self._owns_method_id(selected_method_id):
                logger.debug(f"Order {order.id} has UPS method ID: {selected_method_id}")
                return True

            logger.debug(f"Order {order.id} has no UPS shipping method or method ID")
            return False

        except Exception as e:
            logger.error(f"Error checking if order {order.id} should be handled by UPS: {e}")
            return False

    def order_created(self, order, previous_value, **kwargs):
        """
        No longer needed - UPS now uses direct cache lookup like FedEx
        """
        return previous_value

    def _predict_allocation_warehouse(self, checkout):
        """Predict which warehouse will be allocated for this checkout using Saleor's exact allocation strategy"""
        try:
            from saleor.warehouse.models import Stock, ChannelWarehouse, Allocation
            from saleor.channel import AllocationStrategy
            from collections import defaultdict
            from django.db.models import Sum

            # Get the channel allocation strategy
            channel = checkout.channel
            allocation_strategy = channel.allocation_strategy
            country_code = checkout.shipping_address.country.code if checkout.shipping_address else "US"

            # Get all variants from checkout lines with quantities
            checkout_line_data = []
            for line in checkout.lines.all():
                if line.variant:
                    checkout_line_data.append({
                        'variant': line.variant,
                        'quantity': line.quantity
                    })

            if not checkout_line_data:
                return None

            variants = [data['variant'] for data in checkout_line_data]

            # Get stocks for these variants filtered by channel and country (exact same as Saleor)
            stocks = list(
                Stock.objects.for_channel_and_country(channel.slug, country_code)
                .filter(product_variant__in=variants)
                .select_related('warehouse')
                .values('id', 'product_variant', 'pk', 'quantity', 'warehouse_id')
            )

            if not stocks:
                return None

            # Get existing allocations (same as Saleor's allocation logic)
            stocks_ids = [stock['pk'] for stock in stocks]
            quantity_allocation_list = list(
                Allocation.objects.filter(
                    stock_id__in=stocks_ids,
                    quantity_allocated__gt=0,
                )
                .values("stock")
                .annotate(quantity_allocated_sum=Sum("quantity_allocated"))
            )
            quantity_allocation_for_stocks = defaultdict(int)
            for allocation_data in quantity_allocation_list:
                quantity_allocation_for_stocks[allocation_data["stock"]] += allocation_data["quantity_allocated_sum"]

            # Get warehouse ordering for the channel
            channel_warehouse_ids = list(
                ChannelWarehouse.objects.filter(channel_id=channel.id)
                .values_list('warehouse_id', flat=True)
            )

            # Apply Saleor's exact warehouse sorting logic
            def sort_by_allocation_strategy(stock_data):
                if allocation_strategy == AllocationStrategy.PRIORITIZE_HIGH_STOCK:
                    # Sort by available quantity (total - allocated)
                    available = stock_data['quantity'] - quantity_allocation_for_stocks.get(stock_data['pk'], 0)
                    return available
                elif allocation_strategy == AllocationStrategy.PRIORITIZE_SORTING_ORDER:
                    # Sort by warehouse order within channel
                    warehouse_id = stock_data['warehouse_id']
                    try:
                        return channel_warehouse_ids.index(warehouse_id)
                    except ValueError:
                        return len(channel_warehouse_ids)  # Put unknown warehouses at end
                return 0

            if allocation_strategy == AllocationStrategy.PRIORITIZE_HIGH_STOCK:
                stocks.sort(key=sort_by_allocation_strategy, reverse=True)
            else:
                stocks.sort(key=sort_by_allocation_strategy)

            # Group stocks by variant (same as Saleor)
            variant_to_stocks = defaultdict(list)
            for stock_data in stocks:
                variant_id = stock_data['product_variant']
                variant_to_stocks[variant_id].append(stock_data)

            # Simulate allocation process for each checkout line
            allocation_warehouse = None
            for line_data in checkout_line_data:
                variant = line_data['variant']
                quantity_needed = line_data['quantity']

                # Get sorted stocks for this variant
                variant_stocks = variant_to_stocks[variant.pk]

                # Find first stock that can fulfill this line (same logic as _create_allocations)
                for stock_data in variant_stocks:
                    quantity_available = stock_data['quantity'] - quantity_allocation_for_stocks.get(stock_data['pk'], 0)

                    if quantity_available > 0:
                        # This stock would be allocated from - get its warehouse
                        from saleor.warehouse.models import Warehouse
                        warehouse_id = stock_data['warehouse_id']
                        allocation_warehouse = Warehouse.objects.filter(id=warehouse_id).first()
                        break

                # Use the first allocation found as the primary warehouse
                if allocation_warehouse:
                    break

            return allocation_warehouse

        except Exception as e:
            logger.exception(f"Failed to predict allocation warehouse: {e}")

        return None

    def _get_shipper_from_warehouse(self, checkout_or_order, warehouse=None) -> Optional[Dict[str, Any]]:
        """Extract shipper information from checkout/order warehouse data if available"""
        try:
            # If warehouse is explicitly provided, use it
            if warehouse:
                return self._format_warehouse_as_shipper(warehouse)

            # Handle checkout object
            if hasattr(checkout_or_order, 'lines') and hasattr(checkout_or_order, 'token'):
                # This is a checkout - predict which warehouse will be allocated
                predicted_warehouse = self._predict_allocation_warehouse(checkout_or_order)
                if predicted_warehouse:
                    return self._format_warehouse_as_shipper(predicted_warehouse)

            # Handle order object
            elif hasattr(checkout_or_order, 'lines'):
                lines = checkout_or_order.lines.all()
                for line in lines:
                    if hasattr(line, 'allocations'):
                        allocations = line.allocations.all()
                        for allocation in allocations:
                            if hasattr(allocation, 'stock') and hasattr(allocation.stock, 'warehouse'):
                                warehouse = allocation.stock.warehouse
                                return self._format_warehouse_as_shipper(warehouse)

            return None

        except Exception:
            return None

    def _format_warehouse_as_shipper(self, warehouse) -> Dict[str, Any]:
        """Format warehouse object as UPS shipper information"""
        shipper_info = {
            "Name": getattr(warehouse, 'name', 'Warehouse'),
            "ShipperNumber": self._get("account_number"),
            "Address": {
                "PostalCode": None,
                "CountryCode": "US",
                "City": None,
                "StateProvinceCode": None,
            }
        }

        # Extract address information if available
        if hasattr(warehouse, 'address') and warehouse.address:
            addr = warehouse.address

            # Build address lines
            address_lines = []
            if hasattr(addr, 'street_address_1') and addr.street_address_1:
                address_lines.append(addr.street_address_1)
            if hasattr(addr, 'street_address_2') and addr.street_address_2:
                address_lines.append(addr.street_address_2)

            shipper_info["Address"].update({
                "AddressLine": address_lines[:3] if address_lines else None,
                "City": getattr(addr, 'city', None),
                "StateProvinceCode": getattr(addr, 'country_area', None),
                "PostalCode": getattr(addr, 'postal_code', None),
                "CountryCode": getattr(addr.country, 'code', 'US') if hasattr(addr, 'country') else 'US',
            })

            # Add phone number like FedEx does
            if hasattr(addr, 'phone') and addr.phone:
                shipper_info["Phone"] = str(addr.phone)

        logger.debug(f"Formatted warehouse '{warehouse.name}' as UPS shipper: {shipper_info}")
        return shipper_info

    def _predict_multi_warehouse_allocation(self, checkout):
        """Predict multi-warehouse allocation using Saleor's exact allocation strategy"""
        try:
            from saleor.warehouse.models import Stock, ChannelWarehouse, Allocation
            from saleor.channel import AllocationStrategy
            from collections import defaultdict
            from django.db.models import Sum

            # Get the channel allocation strategy
            channel = checkout.channel
            allocation_strategy = channel.allocation_strategy
            country_code = checkout.shipping_address.country.code if checkout.shipping_address else "US"

            # Get all variants from checkout lines with quantities
            checkout_line_data = []
            for line in checkout.lines.all():
                if line.variant:
                    checkout_line_data.append({
                        'line': line,
                        'variant': line.variant,
                        'quantity': line.quantity
                    })

            if not checkout_line_data:
                return {}

            variants = [data['variant'] for data in checkout_line_data]

            # Get stocks for these variants filtered by channel and country (exact same as Saleor)
            stocks = list(
                Stock.objects.for_channel_and_country(channel.slug, country_code)
                .filter(product_variant__in=variants)
                .select_related('warehouse')
                .values('id', 'product_variant', 'pk', 'quantity', 'warehouse_id', 'warehouse__name')
            )

            if not stocks:
                return {}

            # Get existing allocations (same as Saleor's allocation logic)
            stocks_ids = [stock['pk'] for stock in stocks]
            quantity_allocation_list = list(
                Allocation.objects.filter(
                    stock_id__in=stocks_ids,
                    quantity_allocated__gt=0,
                )
                .values("stock")
                .annotate(quantity_allocated_sum=Sum("quantity_allocated"))
            )
            quantity_allocation_for_stocks = defaultdict(int)
            for allocation_data in quantity_allocation_list:
                quantity_allocation_for_stocks[allocation_data["stock"]] += allocation_data["quantity_allocated_sum"]

            # Get warehouse ordering for the channel
            channel_warehouse_ids = list(
                ChannelWarehouse.objects.filter(channel_id=channel.id)
                .values_list('warehouse_id', flat=True)
            )

            # Apply Saleor's exact warehouse sorting logic
            def sort_by_allocation_strategy(stock_data):
                if allocation_strategy == AllocationStrategy.PRIORITIZE_HIGH_STOCK:
                    # Sort by available quantity (total - allocated)
                    available = stock_data['quantity'] - quantity_allocation_for_stocks.get(stock_data['pk'], 0)
                    return available
                elif allocation_strategy == AllocationStrategy.PRIORITIZE_SORTING_ORDER:
                    # Sort by warehouse order within channel
                    warehouse_id = stock_data['warehouse_id']
                    try:
                        return channel_warehouse_ids.index(warehouse_id)
                    except ValueError:
                        return len(channel_warehouse_ids)  # Put unknown warehouses at end
                return 0

            if allocation_strategy == AllocationStrategy.PRIORITIZE_HIGH_STOCK:
                stocks.sort(key=sort_by_allocation_strategy, reverse=True)
            else:
                stocks.sort(key=sort_by_allocation_strategy)

            # Group stocks by variant (same as Saleor)
            variant_to_stocks = defaultdict(list)
            for stock_data in stocks:
                variant_id = stock_data['product_variant']
                variant_to_stocks[variant_id].append(stock_data)

            # Simulate allocation process for each checkout line
            warehouse_allocations = defaultdict(list)
            for line_data in checkout_line_data:
                line = line_data['line']
                variant = line_data['variant']
                quantity_needed = line_data['quantity']

                # Get sorted stocks for this variant
                variant_stocks = variant_to_stocks[variant.pk]

                # Allocate across warehouses using Saleor's exact logic
                remaining_quantity = quantity_needed
                for stock_data in variant_stocks:
                    if remaining_quantity <= 0:
                        break

                    quantity_available = stock_data['quantity'] - quantity_allocation_for_stocks.get(stock_data['pk'], 0)
                    if quantity_available > 0:
                        # Allocate what we can from this stock
                        quantity_to_allocate = min(remaining_quantity, quantity_available)

                        warehouse_id = stock_data['warehouse_id']
                        warehouse_name = stock_data['warehouse__name']

                        warehouse_allocations[warehouse_id].append({
                            'line': line,
                            'variant': variant,
                            'quantity': quantity_to_allocate,
                            'warehouse_name': warehouse_name
                        })

                        # Update allocated quantity for future iterations
                        quantity_allocation_for_stocks[stock_data['pk']] += quantity_to_allocate
                        remaining_quantity -= quantity_to_allocate

            return dict(warehouse_allocations)

        except Exception as e:
            logger.exception(f"Failed to predict multi-warehouse allocation: {e}")
            return {}

    def _group_items_by_warehouse(self, warehouse_allocations):
        """Group items by warehouse and calculate packaging for each group"""
        warehouse_groups = {}

        for warehouse_id, allocations in warehouse_allocations.items():
            # Build items list for this warehouse
            warehouse_items = []
            dims_map = {}

            for allocation in allocations:
                line = allocation['line']
                quantity = allocation['quantity']
                variant = allocation['variant']

                # Get variant dimensions (reuse existing method logic)
                if variant.id not in dims_map:
                    dims = {"length": 0.0, "width": 0.0, "height": 0.0}
                    for attr in variant.attributes.all():
                        slug = attr.assignment.attribute.slug
                        if slug in {"length_in", "width_in", "height_in"}:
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
                    dims_map[variant.id] = dims

                # Get weight
                w = 0.1  # default kg
                if variant.weight:
                    wt = variant.weight
                    if hasattr(wt, "value"):
                        w = float(wt.value)
                        if hasattr(wt, "unit") and "g" in str(wt.unit).lower():
                            w = w / 1000.0
                    else:
                        w = float(wt)

                dims_cm = dims_map[variant.id]
                L = dims_cm["length"] or 15.0
                W = dims_cm["width"] or 15.0
                H = dims_cm["height"] or 2.5

                # Normalize orientation: L >= W >= H
                dims_sorted = sorted([L, W, H], reverse=True)
                L, W, H = dims_sorted

                # Add items for this allocation
                for _ in range(int(quantity)):
                    warehouse_items.append({
                        "length_cm": L,
                        "width_cm": W,
                        "height_cm": H,
                        "weight_kg": float(w),
                        "variant_id": variant.id,
                    })

            # Sort by volume desc
            warehouse_items.sort(key=lambda x: x["length_cm"] * x["width_cm"] * x["height_cm"], reverse=True)

            # Calculate packaging for this warehouse
            total_weight_kg = sum(i["weight_kg"] for i in warehouse_items) or 0.1
            ups_fit = self._try_pack_into_ups_boxes(warehouse_items)

            if ups_fit:
                code, dims_cm = ups_fit
                packaging_info = {
                    "packaging_type": code,
                    "dims_cm": {
                        "length": int(self._round_up(dims_cm["length_cm"])),
                        "width": int(self._round_up(dims_cm["width_cm"])),
                        "height": int(self._round_up(dims_cm["height_cm"])),
                        "units": "CM",
                    },
                    "total_weight_kg": total_weight_kg
                }
            else:
                dims = self._fallback_your_packaging(warehouse_items)
                packaging_info = {
                    "packaging_type": "YOUR_PACKAGING",
                    "dims_cm": dims,
                    "total_weight_kg": total_weight_kg
                }

            warehouse_groups[warehouse_id] = {
                'allocations': allocations,
                'items': warehouse_items,
                'packaging': packaging_info,
                'warehouse_name': allocations[0]['warehouse_name'] if allocations else f'Warehouse {warehouse_id}'
            }

        return warehouse_groups

    def _get_rates_for_warehouse_groups(self, checkout, warehouse_groups):
        """Get UPS rates for each warehouse group"""
        rates_by_warehouse = {}

        for warehouse_id, group_info in warehouse_groups.items():
            try:
                # Get warehouse object for shipper info
                from saleor.warehouse.models import Warehouse
                warehouse = Warehouse.objects.get(id=warehouse_id)
                logger.debug(f"UPS: Getting rates for warehouse '{warehouse.name}' (ID: {warehouse_id}) with weight {group_info['packaging']['total_weight_kg']}kg")

                packaging = group_info['packaging']
                rates = self._ups_rate_request(
                    checkout.shipping_address,
                    packaging["packaging_type"],
                    packaging["dims_cm"],
                    packaging["total_weight_kg"],
                    checkout,
                    warehouse=warehouse
                )
                logger.debug(f"UPS: Retrieved {len(rates)} rates for warehouse '{warehouse.name}' (ID: {warehouse_id})")

                rates_by_warehouse[warehouse_id] = {
                    'rates': rates,
                    'warehouse_name': group_info['warehouse_name'],
                    'packaging': packaging
                }

            except Exception as e:
                logger.error(f"UPS: Failed to get rates for warehouse {warehouse_id}: {e}")
                rates_by_warehouse[warehouse_id] = {
                    'rates': [],
                    'warehouse_name': group_info['warehouse_name'],
                    'packaging': packaging
                }

        return rates_by_warehouse

    def _aggregate_rates_by_service(self, rates_by_warehouse):
        """Aggregate rates across warehouses by service type"""
        service_aggregates = defaultdict(lambda: {
            'total_cost': Decimal('0'),
            'currency': 'USD',
            'warehouses': [],
            'service_name': ''
        })

        # Sum rates by service code across all warehouses
        for warehouse_id, warehouse_data in rates_by_warehouse.items():
            warehouse_name = warehouse_data['warehouse_name']

            for rate in warehouse_data['rates']:
                service_code = rate['service_code']
                service_name = rate['service_name']
                rate_amount = rate['rate']

                service_aggregates[service_code]['total_cost'] += rate_amount.amount
                service_aggregates[service_code]['currency'] = rate_amount.currency
                service_aggregates[service_code]['service_name'] = service_name
                service_aggregates[service_code]['warehouses'].append({
                    'warehouse_id': warehouse_id,
                    'warehouse_name': warehouse_name,
                    'cost': rate_amount.amount,
                    'packaging': warehouse_data['packaging']
                })

        # Convert to list format
        aggregated_rates = []
        for service_code, data in service_aggregates.items():
            aggregated_rates.append({
                'service_code': service_code,
                'service_name': data['service_name'],
                'rate': Money(data['total_cost'], data['currency']),
                'warehouse_breakdown': data['warehouses']
            })

        return aggregated_rates

    def _create_shipments_for_warehouses(self, order, selected_method_id: str, snapshot):
        """Create multiple UPS shipments for multi-warehouse orders"""
        service_code = self._parse_service_from_method_id(selected_method_id)

        # Get the aggregated rate breakdown for this service
        aggregated_rates = snapshot.get('aggregated_rates', {})
        service_info = aggregated_rates.get(service_code)

        if not service_info:
            raise RuntimeError(f"No rate information found for UPS service {service_code}")

        warehouse_breakdown = service_info.get('warehouse_breakdown', [])
        shipment_results = []

        for warehouse_info in warehouse_breakdown:
            try:
                warehouse_id = warehouse_info['warehouse_id']
                packaging_info = warehouse_info['packaging']

                # Get warehouse object for shipper information
                from saleor.warehouse.models import Warehouse
                warehouse = Warehouse.objects.get(id=warehouse_id)

                # Create individual shipment for this warehouse
                result = self._ups_ship(
                    order=order,
                    service_code=service_code,
                    dims_cm=packaging_info['dims_cm'],
                    total_weight_kg=packaging_info['total_weight_kg'],
                    label_format="PNG",
                    warehouse=warehouse
                )

                result['warehouse_id'] = warehouse_id
                result['warehouse_name'] = warehouse_info['warehouse_name']
                shipment_results.append(result)

            except Exception as e:
                logger.error(f"Failed to create UPS shipment for warehouse {warehouse_id}: {e}")
                continue

        return shipment_results

    def _create_multi_warehouse_fulfillments(self, order, shipment_results, warehouse_groups):
        """Create separate fulfillments for each warehouse with tracking numbers"""
        try:
            from saleor.order.actions import OrderFulfillmentLineInfo, create_fulfillments
            from saleor.plugins.manager import get_plugins_manager
            from saleor.site.models import SiteSettings
            from collections import defaultdict
            from uuid import UUID

            manager = get_plugins_manager(allow_replica=False)
            site_settings = SiteSettings.objects.first()

            if not site_settings:
                logger.error(f"No site settings found for UPS multi-warehouse order {order.id} fulfillment")
                return

            # Create fulfillment for each warehouse that has a successful shipment
            for shipment_result in shipment_results:
                warehouse_id = shipment_result.get('warehouse_id')
                tracking_numbers = shipment_result.get('tracking_numbers', [])

                if not tracking_numbers:
                    logger.warning(f"No tracking number for warehouse {warehouse_id} in UPS order {order.id}")
                    continue

                tracking_number = tracking_numbers[0]  # Use first tracking number

                # Get warehouse group info for this warehouse
                warehouse_group = warehouse_groups.get(warehouse_id)
                if not warehouse_group:
                    logger.error(f"No warehouse group found for warehouse {warehouse_id}")
                    continue

                # Build fulfillment lines for this warehouse only
                fulfillment_lines_for_warehouses: defaultdict[UUID, list[OrderFulfillmentLineInfo]] = defaultdict(list)

                for allocation in warehouse_group['allocations']:
                    line = allocation['line']
                    quantity = allocation['quantity']

                    # Find the corresponding order line
                    order_line = None
                    for ol in order.lines.all():
                        if ol.variant_id == line.variant_id:
                            order_line = ol
                            break

                    if order_line:
                        fulfillment_lines_for_warehouses[UUID(str(warehouse_id))].append({
                            "order_line": order_line,
                            "quantity": quantity
                        })

                if fulfillment_lines_for_warehouses:
                    # Create fulfillment for this warehouse
                    fulfillments = create_fulfillments(
                        user=None,
                        app=None,
                        order=order,
                        fulfillment_lines_for_warehouses=dict(fulfillment_lines_for_warehouses),
                        manager=manager,
                        site_settings=site_settings,
                        notify_customer=True,
                        auto=True,
                        auto_approved=True,
                        allow_stock_to_be_exceeded=False,
                        tracking_number=tracking_number,
                    )
                    logger.info(f"Created UPS fulfillment for warehouse {warehouse_id} with tracking {tracking_number}")

        except Exception as e:
            logger.exception(f"Failed to create UPS multi-warehouse fulfillments for order {order.id}: {e}")
