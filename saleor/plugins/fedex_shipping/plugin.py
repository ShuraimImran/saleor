import requests
from decimal import Decimal
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from saleor.plugins.base_plugin import BasePlugin, ConfigurationTypeField
from prices import Money
from saleor.shipping.interface import ShippingMethodData
import graphene

import logging
from typing import List, Dict, Any, Optional
from collections import defaultdict
from uuid import UUID

import base64
import json

logger = logging.getLogger(__name__)


class FedExShippingPlugin(BasePlugin):
    PLUGIN_ID = "plugin.fedex.shipping"
    PLUGIN_NAME = "FedEx Shipping"
    DEFAULT_ACTIVE = True
    
    DEFAULT_CONFIGURATION = [
        {
            "name": "client_id",
            "value": "",
            "type": ConfigurationTypeField.SECRET,
            "help_text": "FedEx API Client ID",
            "label": "Client ID",
        },
        {
            "name": "client_secret",
            "value": "",
            "type": ConfigurationTypeField.SECRET,
            "help_text": "FedEx API Client Secret",
            "label": "Client Secret",
        },
        {
            "name": "account_number",
            "value": "",
            "type": ConfigurationTypeField.SECRET,
            "help_text": "FedEx Account Number",
            "label": "Account Number",
        },
        # Origin data will be extracted from warehouse automatically
        {
            "name": "use_production",
            "value": False,
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "Use FedEx production API (uncheck for sandbox)",
            "label": "Use Production",
        },
    ]
    
    CONFIG_STRUCTURE = {
        "client_id": {
            "type": ConfigurationTypeField.SECRET,
            "help_text": "FedEx API Client ID",
            "label": "Client ID",
        },
        "client_secret": {
            "type": ConfigurationTypeField.SECRET,
            "help_text": "FedEx API Client Secret",
            "label": "Client Secret",
        },
        "account_number": {
            "type": ConfigurationTypeField.SECRET,
            "help_text": "FedEx Account Number",
            "label": "Account Number",
        },
        # Origin data extracted from warehouse automatically
        "use_production": {
            "name": "use_production",
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "Use FedEx production API (uncheck for sandbox)",
            "label": "Use Production",
        },
    }


    
    FEDEX_ONE_RATE_BOXES = {
        'FEDEX_SMALL_BOX': {
            'length': 31.1, 'width': 27.6, 'height': 3.8,
            'max_weight_kg': 9.0, 'volume': 3303.7
        },
        'FEDEX_MEDIUM_BOX': {
            'length': 33.7, 'width': 29.2, 'height': 6.0,
            'max_weight_kg': 9.0, 'volume': 5905.0
        },
        'FEDEX_LARGE_BOX': {
            'length': 45.2, 'width': 31.4, 'height': 7.6,
            'max_weight_kg': 9.0, 'volume': 10796.3
        },
        'FEDEX_EXTRA_LARGE_BOX': {
            'length': 40.0, 'width': 35.9, 'height': 15.2,
            'max_weight_kg': 9.0, 'volume': 21814.4
        }
    }
    
    def __init__(self, *, configuration, active, channel=None, requestor_getter=None, db_config=None, allow_replica=True):
        super().__init__(
            configuration=configuration,
            active=active,
            channel=channel,
            requestor_getter=requestor_getter,
            db_config=db_config,
            allow_replica=allow_replica
        )
        self.config_dict = {item["name"]: item["value"] for item in self.configuration}

    def _get_config_value(self, key, fallback_setting=None):
        """Get configuration value from plugin config or fallback to Django settings"""
        config_value = self.config_dict.get(key, "")
        if config_value:
            return config_value
        if fallback_setting:
            return getattr(settings, fallback_setting, "")
        return ""

    @classmethod
    def validate_plugin_configuration(cls, plugin_configuration, **kwargs):
        """Validate if provided configuration is correct."""
        configuration = {item["name"]: item["value"] for item in plugin_configuration.configuration}
        
        if not plugin_configuration.active:
            return
        
        required_fields = ["client_id", "client_secret", "account_number"]
        missing_fields = []
        
        for r in required_fields:
            if not (configuration.get(r) or getattr(settings, f"FEDEX_{r.upper()}", "")):
                missing_fields.append(r)
        if missing_fields:
            raise ValidationError(
                f"FedEx plugin missing_fields required config: {', '.join(missing_fields)}"
            )

    def _get_fedex_access_token(self):
        cached_token = cache.get("fedex_access_token")
        if cached_token:
            return cached_token
        
        use_production = self._get_config_value('use_production', 'FEDEX_USE_PRODUCTION') == True
        if use_production:
            base_url = "https://apis.fedex.com/"
        else:
            base_url = "https://apis-sandbox.fedex.com/"
        auth_url = f"{base_url}oauth/token"
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        data = {
            'grant_type': 'client_credentials',
            'client_id': self._get_config_value('client_id', 'FEDEX_CLIENT_ID'),
            'client_secret': self._get_config_value('client_secret', 'FEDEX_CLIENT_SECRET'),
        }

        try:
            response = requests.post(auth_url, headers=headers, data=data)
            response.raise_for_status()
            token_data = response.json()
            access_token = token_data.get("access_token")
            
            if access_token:
                cache.set("fedex_access_token", access_token, 3000)
                
            return access_token
        except Exception as e:
            logger.error(f"FedEx token error: {e}")
            return None

    
    
    def _fits_in_fedex_box(self, item: Dict, box_type: str) -> bool:
        """Check if item fits in specified FedEx One Rate box"""
        if box_type not in self.FEDEX_ONE_RATE_BOXES:
            return False
            
        box = self.FEDEX_ONE_RATE_BOXES[box_type]
        
        if item['weight'] > box['max_weight_kg']:
            return False
        
        item_dims = sorted([item['length'], item['width'], item['height']], reverse=True)
        box_dims = sorted([box['length'], box['width'], box['height']], reverse=True)
        
        return all(item_dim <= box_dim for item_dim, box_dim in zip(item_dims, box_dims))
    
    def _find_best_fedex_box(self, item: Dict) -> Optional[str]:
        """Find the smallest FedEx One Rate box that fits the item"""
        suitable_boxes = []

        for box_type in self.FEDEX_ONE_RATE_BOXES:
            box_info = self.FEDEX_ONE_RATE_BOXES[box_type]
            if self._fits_in_fedex_box(item, box_type):
                suitable_boxes.append((box_type, box_info['volume']))

        if not suitable_boxes:
            return None

        suitable_boxes.sort(key=lambda x: x[1])
        return suitable_boxes[0][0]
    
    
    def _package_items_smart(self, checkout) -> tuple[str, Dict]:
        """Smart packaging algorithm that determines best packaging type and dimensions"""
        if not checkout:
            return "YOUR_PACKAGING", {"length": 30, "width": 30, "height": 15, "units": "CM"}

        items = []
        total_weight_kg = 0.0

        all_dimensions = self._get_all_variant_dimensions_bulk(checkout)

        for line in checkout.lines.all():
            variant = line.variant
            quantity = int(line.quantity or 0)
            if quantity <= 0:
                continue

        # --- weight normalization ---
            variant_weight = line.variant.weight
            if variant_weight:
                if hasattr(variant_weight, "value"):
                    weight_value = float(variant_weight.value)
                    if hasattr(variant_weight, "unit") and "g" in str(variant_weight.unit).lower():
                        weight_value = weight_value / 1000.0
                else:
                    weight_value = float(variant_weight)
                weight_kg = float(weight_value)
            else:
                weight_kg = 0.1

            total_weight_kg += weight_kg * quantity

            # --- dimensions fetch ---
            dimensions_cm = all_dimensions.get(variant.id, {"length": 0.0, "width": 0.0, "height": 0.0})

            length_cm = dimensions_cm["length"] or 15.0
            width_cm  = dimensions_cm["width"]  or 15.0
            height_cm = dimensions_cm["height"] or 2.5

            # === normalize per-item orientation so L ≥ W ≥ H (matches UPS logic) ===
            length_cm, width_cm, height_cm = sorted([length_cm, width_cm, height_cm], reverse=True)

            item = {
                "length": length_cm,
                "width":  width_cm,
                "height": height_cm,
                "weight": weight_kg,
                "quantity": quantity,
                "variant_id": variant.id,
            }
            items.append(item)



        # --- FedEx One Rate path (uses normalized items) ---
        if total_weight_kg <= 22.6796:  # ~50 lb

            combined_length = 0.0
            combined_width  = 0.0
            combined_height = 0.0
            combined_weight = 0.0

            for it in items:
                q = it["quantity"]
                combined_length = max(combined_length, it["length"])
                combined_width  = max(combined_width,  it["width"])
                combined_height += it["height"] * q
                combined_weight += it["weight"] * q

            combined_item = {
                "length": combined_length,
                "width": combined_width,
                "height": combined_height,
                "weight": combined_weight,
            }

            best_box_type = self._find_best_fedex_box(combined_item)
            if best_box_type:
                box_info = self.FEDEX_ONE_RATE_BOXES[best_box_type]
                return best_box_type, {
                    "length": int(box_info["length"]),
                    "width":  int(box_info["width"]),
                    "height": int(box_info["height"]),
                    "units": "CM",
                }

        # --- Fallback: YOUR_PACKAGING with normalized aggregation (max L/W, sum H) ---

        total_length = 0.0
        total_width  = 0.0
        total_height = 0.0

        for it in items:
            q = it["quantity"]
            total_length = max(total_length, it["length"])
            total_width  = max(total_width,  it["width"])
            total_height += it["height"] * q

        if total_length == 0 or total_width == 0 or total_height == 0:
            return "YOUR_PACKAGING", {"length": 30, "width": 30, "height": 15, "units": "CM"}

        # ceil to whole cm and clamp to FedEx max 108 in (274 cm)
        from math import ceil
        final_length = max(15, min(274, int(ceil(total_length))))
        final_width  = max(15, min(274, int(ceil(total_width))))
        final_height = max(3,  min(274, int(ceil(total_height))))


        return "YOUR_PACKAGING", {
            "length": final_length,
            "width":  final_width,
            "height": final_height,
            "units": "CM",
        }


    def _convert_inches_to_cm(self, inches_value):
        """Convert inches to centimeters (1 inch = 2.54 cm)"""
        if not inches_value:
            return 0.0
        try:
            return float(inches_value) * 2.54
        except (ValueError, TypeError):
            return 0.0

    def _get_all_variant_dimensions_bulk(self, checkout):
        """Get dimensions for all variants in checkout with optimized queries"""
        variants = [line.variant for line in checkout.lines.all()]
        
        if not variants:
            return {}
        
        attribute_map = {'length_in', 'width_in', 'height_in'}
        
        variants_with_attrs = type(variants[0]).objects.filter(
            id__in=[v.id for v in variants]
        ).prefetch_related(
            'attributes__assignment__attribute',
            'attributes__values'
        )
        
        variant_dimensions = {}
        for variant in variants_with_attrs:
            dimensions = {'length': 0.0, 'width': 0.0, 'height': 0.0}
            
            for attr in variant.attributes.all():
                slug = attr.assignment.attribute.slug
                if slug in attribute_map:
                    value = attr.values.first()
                    if value and value.name:
                        try:
                            dim_name = slug.replace('_in', '')
                            inches_value = float(value.name)
                            dimensions[dim_name] = self._convert_inches_to_cm(inches_value)
                        except (ValueError, TypeError):
                            pass
            
            variant_dimensions[variant.id] = dimensions
        
        return variant_dimensions

    def _get_all_variant_dimensions_bulk_for_order(self, order):
        """Get dimensions for all variants in order with optimized queries"""
        variants = [line.variant for line in order.lines.all()]

        if not variants:
            return {}

        attribute_map = {'length_in', 'width_in', 'height_in'}

        variants_with_attrs = type(variants[0]).objects.filter(
            id__in=[v.id for v in variants]
        ).prefetch_related(
            'attributes__assignment__attribute',
            'attributes__values'
        )

        variant_dimensions = {}
        for variant in variants_with_attrs:
            dimensions = {'length': 0.0, 'width': 0.0, 'height': 0.0}

            for attr in variant.attributes.all():
                slug = attr.assignment.attribute.slug
                if slug in attribute_map:
                    value = attr.values.first()
                    if value and value.name:
                        try:
                            dim_name = slug.replace('_in', '')
                            inches_value = float(value.name)
                            dimensions[dim_name] = self._convert_inches_to_cm(inches_value)
                        except (ValueError, TypeError):
                            pass

            variant_dimensions[variant.id] = dimensions

        return variant_dimensions

    def _package_items_smart_for_order(self, order) -> tuple[str, Dict]:
        """Smart packaging algorithm for orders (same logic as checkout)"""
        if not order:
            return "YOUR_PACKAGING", {"length": 30, "width": 30, "height": 15, "units": "CM"}

        items = []
        total_weight_kg = 0.0

        all_dimensions = self._get_all_variant_dimensions_bulk_for_order(order)

        for line in order.lines.all():
            variant = line.variant
            quantity = int(line.quantity or 0)
            if quantity <= 0:
                continue

            # Weight normalization
            variant_weight = variant.weight
            if variant_weight:
                if hasattr(variant_weight, "value"):
                    weight_value = float(variant_weight.value)
                    if hasattr(variant_weight, "unit") and "g" in str(variant_weight.unit).lower():
                        weight_value = weight_value / 1000.0
                else:
                    weight_value = float(variant_weight)
                weight_kg = float(weight_value)
            else:
                weight_kg = 0.1

            total_weight_kg += weight_kg * quantity

            # Dimensions fetch
            dimensions_cm = all_dimensions.get(variant.id, {"length": 0.0, "width": 0.0, "height": 0.0})

            length_cm = dimensions_cm["length"] or 15.0
            width_cm  = dimensions_cm["width"]  or 15.0
            height_cm = dimensions_cm["height"] or 2.5

            # Normalize per-item orientation so L ≥ W ≥ H
            length_cm, width_cm, height_cm = sorted([length_cm, width_cm, height_cm], reverse=True)

            item = {
                "length": length_cm,
                "width":  width_cm,
                "height": height_cm,
                "weight": weight_kg,
                "quantity": quantity,
                "variant_id": variant.id,
            }
            items.append(item)



        # FedEx One Rate path
        if total_weight_kg <= 22.6796:  # ~50 lb

            combined_length = 0.0
            combined_width  = 0.0
            combined_height = 0.0
            combined_weight = 0.0

            for it in items:
                q = it["quantity"]
                combined_length = max(combined_length, it["length"])
                combined_width  = max(combined_width,  it["width"])
                combined_height += it["height"] * q
                combined_weight += it["weight"] * q

            combined_item = {
                "length": combined_length,
                "width": combined_width,
                "height": combined_height,
                "weight": combined_weight,
            }

            best_box_type = self._find_best_fedex_box(combined_item)
            if best_box_type:
                box_info = self.FEDEX_ONE_RATE_BOXES[best_box_type]
                return best_box_type, {
                    "length": int(box_info["length"]),
                    "width":  int(box_info["width"]),
                    "height": int(box_info["height"]),
                    "units": "CM",
                }

        # Fallback: YOUR_PACKAGING with normalized aggregation
        total_length = 0.0
        total_width  = 0.0
        total_height = 0.0

        for it in items:
            q = it["quantity"]
            total_length = max(total_length, it["length"])
            total_width  = max(total_width,  it["width"])
            total_height += it["height"] * q

        if total_length == 0 or total_width == 0 or total_height == 0:
            return "YOUR_PACKAGING", {"length": 30, "width": 30, "height": 15, "units": "CM"}

        # Ceil to whole cm and clamp to FedEx max 108 in (274 cm)
        from math import ceil
        final_length = max(15, min(274, int(ceil(total_length))))
        final_width  = max(15, min(274, int(ceil(total_width))))
        final_height = max(3,  min(274, int(ceil(total_height))))


        return "YOUR_PACKAGING", {
            "length": final_length,
            "width":  final_width,
            "height": final_height,
            "units": "CM",
        }

    
    def _get_all_fedex_rates(self, address, weight_kg, packaging_type, package_dimensions, checkout=None):
        """Get all available FedEx shipping rates in a single API call"""
        token = self._get_fedex_access_token()
        if not token:
            logger.error("No FedEx access token available\n")
            return []

        recipient_address = {
            "postalCode": address.postal_code,
            "countryCode": address.country.code,
        }
        
        if address.city:
            recipient_address["city"] = address.city
        if address.country_area:
            recipient_address["stateOrProvinceCode"] = address.country_area
        if address.street_address_1:
            recipient_address["streetLines"] = [address.street_address_1]
            if address.street_address_2:
                recipient_address["streetLines"].append(address.street_address_2)
        
        recipient_address["residential"] = True
        # Get shipper address from warehouse data
        shipper_from_warehouse = self._get_shipper_from_warehouse(checkout)
        if not shipper_from_warehouse:
            logger.error("No warehouse information found for FedEx rate request - cannot determine origin address")
            raise RuntimeError("FedEx shipping requires warehouse address information. Please ensure proper warehouse allocation.")

        # For rate requests, FedEx only needs postalCode and countryCode
        warehouse_address = shipper_from_warehouse["address"]
        shipper_address = {
            "postalCode": warehouse_address.get("postalCode"),
            "countryCode": warehouse_address.get("countryCode", "US"),
        }
        
        package_item = {
            "weight": {
                "units": "KG",
                "value": float(weight_kg),
            }
        }
        
        if packaging_type not in self.FEDEX_ONE_RATE_BOXES:
            package_item["dimensions"] = package_dimensions
        
        payload = {
            "accountNumber": {"value": self._get_config_value('account_number', 'FEDEX_ACCOUNT_NUMBER')},
            "requestedShipment": {
                "shipper": {
                    "address": shipper_address
                },
                "recipient": {
                    "address": recipient_address 
                },
                "pickupType": "USE_SCHEDULED_PICKUP",
                "rateRequestType": ["LIST", "ACCOUNT"],
                "requestedPackageLineItems": [package_item],
                "packagingType": packaging_type,
                "rateRequestControlParameters": {"returnTransitTimes": True}
            },
        }
        
        if packaging_type in self.FEDEX_ONE_RATE_BOXES:
            payload["requestedShipment"]["specialServicesRequested"] = {
                "specialServiceTypes": ["FEDEX_ONE_RATE"]
            }
        
        # Extract origin country from warehouse
        origin_country = shipper_address.get("countryCode", "US")
        dest_country = address.country.code
        if origin_country != dest_country:
            payload["requestedShipment"]["customsClearanceDetail"] = {
                "commercialInvoice": {
                    "shipmentPurpose": "SOLD"
                },
                "dutiesPayment": {
                    "paymentType": "SENDER"
                }
            }

        headers = {
            "Content-Type": "application/json",
            "X-locale": "en_US",
            "Authorization": f"Bearer {token}",
        }

        try:
            use_production = self._get_config_value('use_production', 'FEDEX_USE_PRODUCTION') == True
            if use_production:
                base_url = "https://apis.fedex.com/"
            else:
                base_url = "https://apis-sandbox.fedex.com/"
            request_url = f"{base_url}rate/v1/rates/quotes"
            response = requests.post(
                request_url,
                json=payload,
                headers=headers,
                timeout=60,
            )
            response.raise_for_status()
            try:
                data = response.json()
            except Exception as e:
                logger.error(f"FedEx Rate API: Failed to parse JSON response: {e}. Response text: {response.text}")
                raise

            available_services = []
            if "output" in data and "rateReplyDetails" in data["output"]:
                for detail in data["output"]["rateReplyDetails"]:
                    service_type = detail["serviceType"]
                    service_name = detail.get("serviceName", f"FedEx {service_type}")
                    shipment = detail["ratedShipmentDetails"][0]
                    amount = Decimal(shipment["totalNetCharge"])
                    currency = shipment["currency"]

                    available_services.append({
                        "service_type": service_type,
                        "service_name": service_name,
                        "rate": Money(amount, currency)
                    })
            return available_services

        except Exception as e:
            logger.error(f"FedEx Rate API request failed: {e}")
            return []

    def _parse_service_from_method_id(self, method_id: str) -> str:
        """
        Accepts:
          - GraphQL global id (for 'app', e.g., 'plugin.fedex.shipping:fedex_ground' etc.)
          - 'plugin.fedex.shipping:FEDEX_GROUND'
          - 'FEDEX_GROUND'
        Returns the upper-cased FedEx service type (e.g., 'FEDEX_GROUND').
        """
        try:
            _type, raw = graphene.Node.from_global_id(method_id)
            method_id = raw
        except Exception:
            pass
        svc = method_id.split(":", 1)[-1]
        return svc.upper()

    def _get_cache_key(self, checkout_or_order):
        """Get cache key using checkout token"""
        if hasattr(checkout_or_order, 'token'):
            return f"fedex_snapshot_{checkout_or_order.token}"
        elif hasattr(checkout_or_order, 'checkout_token'):
            return f"fedex_snapshot_{checkout_or_order.checkout_token}"
        return None

    def _cache_rate_snapshot(
        self,
        checkout,
        packaging_type: str,
        package_dimensions: Dict[str, Any],
        total_weight_kg: float,
        rates: List[Dict[str, Any]],
    ) -> None:
        """Store snapshot using checkout token as key"""
        cache_key = self._get_cache_key(checkout)
        if not cache_key:
            return

        by_code = {
            r["service_type"]: {
                "service_name": r["service_name"],
                "amount": str(r["rate"].amount),
                "currency": str(r["rate"].currency),
            }
            for r in rates
        }
        snapshot = {
            "packaging_type": packaging_type,
            "dims_cm": package_dimensions if packaging_type not in self.FEDEX_ONE_RATE_BOXES else None,
            "total_weight_kg": float(total_weight_kg),
            "rates_by_service": by_code,
            "is_fedex_one_rate": packaging_type in self.FEDEX_ONE_RATE_BOXES,
        }

        # Store in cache for 15 minutes
        cache.set(cache_key, snapshot, timeout=15 * 60)

    def _load_snapshot_from_order(self, order) -> Optional[Dict[str, Any]]:
        """Load snapshot from cache using checkout token"""
        cache_key = self._get_cache_key(order)
        if cache_key:
            return cache.get(cache_key)
        return None

    def _fedex_ship(
        self,
        order,
        service_type: str,
        packaging_type: str,
        dims_cm: Optional[Dict[str, Any]],
        total_weight_kg: float,
        is_fedex_one_rate: bool = False,
        label_format: str = "PNG",
    ) -> Dict[str, Any]:
        token = self._get_fedex_access_token()
        if not token:
            raise RuntimeError("FedEx OAuth token unavailable")

        use_production = self._get_config_value("use_production", "FEDEX_USE_PRODUCTION") is True
        base_url = "https://apis.fedex.com/" if use_production else "https://apis-sandbox.fedex.com/"
        url = f"{base_url}ship/v1/shipments"

        # --- shipper from warehouse (required) ---
        shipper_from_warehouse = self._get_shipper_from_warehouse(order)

        if not shipper_from_warehouse:
            logger.error("No warehouse information found for FedEx shipment - cannot create shipper configuration")
            raise RuntimeError("FedEx shipping requires warehouse address information. Please ensure the order has proper warehouse allocation.")

        shipper = shipper_from_warehouse

        # --- recipient from order ---
        to = order.shipping_address
        recip_streets = [s for s in [to.street_address_1, to.street_address_2] if s]
        recipient = {
            "contact": {
                "personName": f"{to.first_name or ''} {to.last_name or ''}".strip() or (getattr(order, "user_email", "") or "Recipient"),
                "phoneNumber": str(getattr(to, "phone", "")) if getattr(to, "phone", None) else None,
                "companyName": getattr(to, "company_name", None) or None,
                "emailAddress": getattr(order, "user_email", None) or None,
            },
            "address": {
                "streetLines": recip_streets[:3] or None,
                "city": to.city,
                "stateOrProvinceCode": to.country_area or None,
                "postalCode": to.postal_code,
                "countryCode": to.country.code,
                "residential": True,
            },
        }

        # --- package (convert to inches and pounds for FedEx Ship API) ---
        weight_lb = float(max(0.1, float(total_weight_kg))) * 2.20462  # kg to lb

        # For FedEx One Rate, don't include package details in requestedPackageLineItems
        if is_fedex_one_rate:
            pkg = {}
        else:
            pkg = {
                "weight": {"units": "LB", "value": weight_lb},
            }
            if dims_cm:
                # Convert cm to inches (1 cm = 0.393701 in)
                pkg["dimensions"] = {
                    "length": int(dims_cm["length"] * 0.393701),
                    "width": int(dims_cm["width"] * 0.393701),
                    "height": int(dims_cm["height"] * 0.393701),
                    "units": "IN",
                }

        payload = {
            "labelResponseOptions": "LABEL",
            "accountNumber": {"value": self._get_config_value("account_number", "FEDEX_ACCOUNT_NUMBER")},
            "requestedShipment": {
                "shipper": {"address": shipper["address"], "contact": shipper["contact"]},
                "recipients": [{"address": recipient["address"], "contact": recipient["contact"]}],
                "serviceType": service_type,
                "packagingType": packaging_type,
                "pickupType": "USE_SCHEDULED_PICKUP",
                "shippingChargesPayment": {"paymentType": "SENDER"},
                "labelSpecification": {
                    "labelFormatType": "COMMON2D",
                    "imageType": label_format.upper(),
                    "labelStockType": "PAPER_4X6",
                },
            },
        }

        # Add package line items only for non-One Rate shipments
        if not is_fedex_one_rate and pkg:
            payload["requestedShipment"]["requestedPackageLineItems"] = [pkg]

        # Add special services for FedEx One Rate
        if is_fedex_one_rate:
            payload["requestedShipment"]["shipmentSpecialServices"] = {
                "specialServiceTypes": ["FEDEX_ONE_RATE"]
            }
            payload["requestedShipment"]["requestedPackageLineItems"] = [pkg]

        headers = {
            "Content-Type": "application/json",
            "X-locale": "en_US",
            "Authorization": f"Bearer {token}",
        }
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            logger.error(f"FedEx Ship API error: {e} - Response: {resp.text}")
            raise

        data = resp.json()
        out = data.get("output") or {}
        txs = out.get("transactionShipments") or []
        if isinstance(txs, dict):
            txs = [txs]

        labels, trackings, shipment_id = [], [], None
        if txs:
            t0 = txs[0]
            shipment_id = t0.get("masterTrackingNumber") or t0.get("shipmentId") or t0.get("trackingNumber")
            pieces = t0.get("pieceResponses") or []
            if isinstance(pieces, dict):
                pieces = [pieces]
            for p in pieces:
                tn = p.get("trackingNumber")
                if tn:
                    trackings.append(tn)
                for d in (p.get("packageDocuments") or []):
                    img_b64 = d.get("encodedLabel")
                    if img_b64:
                        try:
                            labels.append({"tracking": tn, "bytes": base64.b64decode(img_b64), "format": label_format.upper()})
                        except Exception:
                            pass
                    url = d.get("url")
                    if url:
                        labels.append({"tracking": tn, "url": url})

        return {"shipment_id": shipment_id, "tracking_numbers": trackings, "labels": labels}


    def create_shipment(
        self,
        order,
        selected_method_id: str,
        label_format: str = "PNG",
        snapshot_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Create a FedEx shipment/label using the stored rate snapshot or order data.
        selected_method_id: the id you returned in get_shipping_methods_for_checkout (global id OK)
        label_format: "PNG" | "PDF" | "ZPL" (as supported by your FedEx account)
        snapshot_override: set to bypass metadata/cache lookup if you want
        """
        service_type = self._parse_service_from_method_id(selected_method_id)
        snap = snapshot_override or self._load_snapshot_from_order(order)
        
        if not snap:
            snap = self._create_snapshot_from_order(order)
            if not snap:
                raise RuntimeError(
                    "FedEx rate snapshot not found and could not be created from order data. "
                    "Unable to determine shipping details for FedEx shipment."
                )

        packaging_type = snap.get("packaging_type") or "YOUR_PACKAGING"
        dims_cm = snap.get("dims_cm")
        total_weight_kg = float(snap.get("total_weight_kg", 0.1))
        is_fedex_one_rate = snap.get("is_fedex_one_rate", False)

        # proceed with Ship API
        return self._fedex_ship(order, service_type, packaging_type, dims_cm, total_weight_kg, is_fedex_one_rate, label_format)

    def _create_snapshot_from_order(self, order) -> Optional[Dict[str, Any]]:
        """Create a shipping snapshot from order data using same logic as checkout"""
        try:
            packaging_type, package_dimensions = self._package_items_smart_for_order(order)

            # Calculate total weight
            total_weight_kg = 0.0
            for line in order.lines.all():
                variant = line.variant
                quantity = line.quantity

                variant_weight = variant.weight
                if variant_weight:
                    if hasattr(variant_weight, "value"):
                        weight_value = float(variant_weight.value)
                        if hasattr(variant_weight, "unit") and "g" in str(variant_weight.unit).lower():
                            weight_value = weight_value / 1000.0
                    else:
                        weight_value = float(variant_weight)
                    weight_kg = float(weight_value)
                else:
                    weight_kg = 0.1

                total_weight_kg += weight_kg * quantity

            total_weight_kg = max(total_weight_kg, 0.1)

            snapshot = {
                "packaging_type": packaging_type,
                "dims_cm": package_dimensions if packaging_type not in self.FEDEX_ONE_RATE_BOXES else None,
                "total_weight_kg": total_weight_kg,
                "is_fedex_one_rate": packaging_type in self.FEDEX_ONE_RATE_BOXES,
            }

            return snapshot

        except Exception:
            return None

    def get_shipping_methods_for_checkout(self, checkout, previous_value):
        address = checkout.shipping_address
        if not address:
            return previous_value or []

        weight = 0
        for line in checkout.lines.all():
            variant = line.variant
            quantity = line.quantity
            variant_weight = line.variant.weight
            
            
            if variant_weight:
                if hasattr(variant_weight, 'value'):
                    weight_value = float(variant_weight.value)
                    if hasattr(variant_weight, 'unit') and 'g' in str(variant_weight.unit):
                        weight_value = weight_value / 1000
                else:
                    weight_value = float(variant_weight)
                
                weight += quantity * weight_value
        
        weight = max(weight, 0.1)

        # Calculate package dimensions using smart packaging
        packaging_type, package_dimensions = self._package_items_smart(checkout)

        available_services = self._get_all_fedex_rates(address, weight, packaging_type, package_dimensions, checkout)
        
        fedex_methods = []
        for service in available_services:
            service_type = service["service_type"]
            service_name = service["service_name"]
            rate = service["rate"]
            external_id = graphene.Node.to_global_id("app", f"{self.PLUGIN_ID}:{service_type.lower()}")

            
            fedex_methods.append(
                ShippingMethodData(
                    id=external_id,
                    name=service_name,
                    price=rate,
                )
            )

        # Store snapshot for later shipment creation (reuse already calculated values)
        try:
            self._cache_rate_snapshot(
                checkout=checkout,
                packaging_type=packaging_type,
                package_dimensions=package_dimensions,
                total_weight_kg=float(weight),
                rates=available_services,
            )
        except Exception:
            pass


        return (previous_value or []) + fedex_methods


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
                # Convert shipping method name to FedEx service type
                fedex_service = self._map_shipping_name_to_fedex_service(order.shipping_method_name)
                if fedex_service:
                    sel = f"{self.PLUGIN_ID}:{fedex_service}"
                    
        except Exception as e:
            logger.error(f"Error getting selected method ID from order: {e}")
            
        return sel

    def _map_shipping_name_to_fedex_service(self, shipping_name: str) -> Optional[str]:
        """Map shipping method name to FedEx service type by normalizing the name"""
        if not shipping_name:
            return None
            
        # Check if this is a FedEx shipping method first
        if not self._is_fedex_shipping_method(shipping_name.upper()):
            return None

        # Normalize the shipping method name to FedEx service type format
        return self._normalize_shipping_name_to_service_type(shipping_name)

    def _normalize_shipping_name_to_service_type(self, shipping_name: str) -> str:
        """Normalize shipping method name to FedEx service type format"""
        import re
        
        # Remove trademark symbols (®, ™, ©) and other special characters
        normalized = re.sub(r'[®™©]', '', shipping_name)
        
        # Remove other special characters but keep spaces, letters, numbers
        normalized = re.sub(r'[^\w\s]', '', normalized)
        
        # Replace multiple spaces with single space and strip
        normalized = re.sub(r'\s+', ' ', normalized).strip()
        
        # Convert to uppercase
        normalized = normalized.upper()
        
        # Add underscores around numbers (e.g., "2DAY" -> "2_DAY", "FEDEX 2DAY" -> "FEDEX_2_DAY")
        # This regex finds transitions from letter to number or number to letter
        normalized = re.sub(r'([A-Z])(\d)', r'\1_\2', normalized)  # Letter to number
        normalized = re.sub(r'(\d)([A-Z])', r'\1_\2', normalized)  # Number to letter
        
        # Replace spaces with underscores
        normalized = normalized.replace(' ', '_')
        
        # Clean up multiple underscores and remove leading/trailing underscores
        normalized = re.sub(r'_+', '_', normalized)
        normalized = normalized.strip('_')
        
        return normalized

    def _is_fedex_shipping_method(self, shipping_name_upper: str) -> bool:
        """Check if the shipping method name indicates it's a FedEx method"""
        fedex_indicators = [
            'FEDEX',
            'FDX',
        ]
        
        # Check if any FedEx indicators are in the name
        for indicator in fedex_indicators:
            if indicator in shipping_name_upper:
                return True
                
        # Check for specific FedEx service names that might not have "FEDEX" prefix
        fedex_service_names = [
            'EXPRESS SAVER',
            'STANDARD OVERNIGHT', 
            'PRIORITY OVERNIGHT',
            'FIRST OVERNIGHT',
        ]
        
        for service_name in fedex_service_names:
            if service_name in shipping_name_upper:
                # Additional check to make sure it's not UPS (e.g., "UPS EXPRESS SAVER" should return False)
                if 'UPS' not in shipping_name_upper and 'USPS' not in shipping_name_upper:
                    return True

        return False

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

    def _get_shipper_from_warehouse(self, checkout_or_order) -> Optional[Dict[str, Any]]:
        """Extract shipper information from checkout/order warehouse data if available"""
        try:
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
        """Format warehouse object as FedEx shipper information"""
        shipper_info = {
            "contact": {
                "personName": getattr(warehouse, 'name', 'Warehouse'),
                "companyName": getattr(warehouse, 'name', None),
                "phoneNumber": None,
                "emailAddress": getattr(warehouse, 'email', None),
            },
            "address": {
                "streetLines": [],
                "city": None,
                "stateOrProvinceCode": None,
                "postalCode": None,
                "countryCode": "US",
            }
        }
        
        # Extract address information if available
        if hasattr(warehouse, 'address') and warehouse.address:
            addr = warehouse.address
            
            # Build street lines
            street_lines = []
            if hasattr(addr, 'street_address_1') and addr.street_address_1:
                street_lines.append(addr.street_address_1)
            if hasattr(addr, 'street_address_2') and addr.street_address_2:
                street_lines.append(addr.street_address_2)
            
            shipper_info["address"].update({
                "streetLines": street_lines[:3] if street_lines else None,
                "city": getattr(addr, 'city', None),
                "stateOrProvinceCode": getattr(addr, 'country_area', None),
                "postalCode": getattr(addr, 'postal_code', None),
                "countryCode": getattr(addr.country, 'code', 'US') if hasattr(addr, 'country') else 'US',
            })
        

            shipper_info["contact"]["phoneNumber"] = str(getattr(addr, 'phone', None)) if getattr(addr, 'phone', None) else None

        return shipper_info


    def _owns_method_id(self, method_id: Optional[str]) -> bool:
        if not method_id:
            return False
        try:
            _type, raw = graphene.Node.from_global_id(method_id)
            method_id = raw
        except Exception:
            pass
        prefix = f"{self.PLUGIN_ID}:"
        return isinstance(method_id, str) and prefix in method_id
    

    
    def order_fully_paid(self, order, previous_value, **kwargs):
        """
        Buy the label once the order is fully paid and create fulfillment with tracking number.
        Only act if this plugin owns the selected shipping method and it's a FedEx shipping method.
        """


        try:
            # First check if this order uses FedEx shipping
            if not self._should_handle_order(order):
                return previous_value

            selected_method_id = self._get_selected_method_id_from_order(order)

            if not self._owns_method_id(selected_method_id):
                return previous_value

            if selected_method_id is None:
                return previous_value

            # Create FedEx shipment and get tracking number
            result = self.create_shipment(order, selected_method_id, label_format="PNG")
            tracking_numbers = result.get("tracking_numbers", [])

            if tracking_numbers:
                # Create fulfillment with tracking number
                self._create_order_fulfillment(order, tracking_numbers[0])
              

            # Store shipment result in metadata for reference
            if hasattr(order, "store_value_in_private_metadata"):
                try:
                    order.store_value_in_private_metadata(items=[
                        (f"{self.PLUGIN_ID}.last_shipment_result", json.dumps(result))
                    ])
                    order.save(update_fields=["private_metadata"])
                except (TypeError, ValueError):
                    # Skip if result is not JSON serializable
                    pass

        except Exception as e:
            logger.exception("%s: order_fully_paid shipment error on order %s: %s",
                             self.PLUGIN_NAME, order.id, e)
        return previous_value

    def _should_handle_order(self, order) -> bool:
        """Check if this order should be handled by FedEx plugin"""
        try:
            # Check shipping method name first
            if hasattr(order, 'shipping_method_name') and order.shipping_method_name:
                if self._is_fedex_shipping_method(order.shipping_method_name.upper()):
                    return True
                else:
                    return False
            
            # Check if we have a method ID that belongs to us
            selected_method_id = self._get_selected_method_id_from_order(order)
            if selected_method_id and self._owns_method_id(selected_method_id):
                return True
                
            return False
            
        except Exception as e:
            logger.error(f"Error checking if order should be handled by FedEx: {e}")
            return False

    def _create_order_fulfillment(self, order, tracking_number: str):
        """Create fulfillment for the order with tracking number from FedEx shipment"""
        try:
            # Import required classes for fulfillment creation
            from saleor.order.actions import OrderFulfillmentLineInfo, create_fulfillments
            from saleor.plugins.manager import get_plugins_manager
            from saleor.site.models import SiteSettings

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
                logger.error(f"No warehouse allocations found for FedEx order {order.id}")
                return

            # Get required objects for fulfillment creation
            manager = get_plugins_manager(allow_replica=False)
            site_settings = SiteSettings.objects.first()

            if not site_settings:
                logger.error(f"No site settings found for FedEx order {order.id} fulfillment")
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
            logger.exception(f"Failed to create fulfillment for FedEx order {order.id}: {e}")

    # >>> CHANGED SIGNATURE ONLY: add **kwargs to avoid unexpected kwarg errors
    def order_created(self, order, previous_value, **kwargs):
        """
        If invoked by Saleor, copy the cached checkout snapshot into order.private_metadata so
        create_shipment() can find it later. Your code should store order.metadata['checkout_token'] if needed.
        """
        return previous_value
