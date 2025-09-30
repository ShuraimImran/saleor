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
import json
from collections import defaultdict

logger = logging.getLogger(__name__)


class USPSShippingPlugin(BasePlugin):
    PLUGIN_ID = "plugin.usps.shipping"
    PLUGIN_NAME = "USPS Shipping"
    DEFAULT_ACTIVE = True
    
    DEFAULT_CONFIGURATION = [
        {"name": "client_id", "value": ""},
        {"name": "client_secret", "value": ""},
        {"name": "use_production", "value": "false"},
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
            "help_text": "USPS API Client ID from developers.usps.com",
            "label": "Client ID",
        },
        "client_secret": {
            "type": ConfigurationTypeField.SECRET,
            "help_text": "USPS API Client Secret from developers.usps.com",
            "label": "Client Secret",
        },

        "use_production": {
            "type": ConfigurationTypeField.BOOLEAN,
            "help_text": "Use production USPS API",
            "label": "Use Production API",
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

    # USPS Priority Mail Express boxes
    USPS_PRIORITY_EXPRESS_BOXES = {
        'FLAT RATE ENVELOPE': {
            'length': 31.1, 'width': 24.1, 'height': 0.3,
            'max_weight_lbs': 70, 'service': 'Priority Mail Express'
        },
        'LEGAL FLAT RATE ENVELOPE': {
            'length': 38.1, 'width': 24.1, 'height': 0.3,
            'max_weight_lbs': 70, 'service': 'Priority Mail Express'
        },
        'PADDED FLAT RATE ENVELOPE': {
            'length': 31.1, 'width': 24.1, 'height': 2.5,
            'max_weight_lbs': 70, 'service': 'Priority Mail Express'
        },
        'SMALL FLAT RATE BOX': {
            'length': 22.2, 'width': 13.7, 'height': 6.0,
            'max_weight_lbs': 70, 'service': 'Priority Mail Express'
        },
        'MEDIUM FLAT RATE BOX': {
            'length': 28.6, 'width': 22.2, 'height': 15.2,
            'max_weight_lbs': 70, 'service': 'Priority Mail Express'
        },
        'LARGE FLAT RATE BOX': {
            'length': 30.5, 'width': 30.5, 'height': 15.2,
            'max_weight_lbs': 70, 'service': 'Priority Mail Express'
        }
    }

    # USPS Priority Mail boxes
    USPS_PRIORITY_BOXES = {
        'FLAT RATE ENVELOPE': {
            'length': 31.1, 'width': 24.1, 'height': 0.3,
            'max_weight_lbs': 70, 'service': 'Priority Mail'
        },
        'LEGAL FLAT RATE ENVELOPE': {
            'length': 38.1, 'width': 24.1, 'height': 0.3,
            'max_weight_lbs': 70, 'service': 'Priority Mail'
        },
        'PADDED FLAT RATE ENVELOPE': {
            'length': 31.1, 'width': 24.1, 'height': 2.5,
            'max_weight_lbs': 70, 'service': 'Priority Mail'
        },
        'SMALL FLAT RATE BOX': {
            'length': 22.2, 'width': 13.7, 'height': 6.0,
            'max_weight_lbs': 70, 'service': 'Priority Mail'
        },
        'MEDIUM FLAT RATE BOX': {
            'length': 28.6, 'width': 22.2, 'height': 15.2,
            'max_weight_lbs': 70, 'service': 'Priority Mail'
        },
        'LARGE FLAT RATE BOX': {
            'length': 30.5, 'width': 30.5, 'height': 15.2,
            'max_weight_lbs': 70, 'service': 'Priority Mail'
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
        
        required_fields = ["client_id", "client_secret"]
        missing_fields = []
        
        for field in required_fields:
            config_value = configuration.get(field, "")
            fallback_setting = f"USPS_{field.upper()}"
            fallback_value = getattr(settings, fallback_setting, "")
            
            if not config_value and not fallback_value:
                missing_fields.append(field)
        
        if missing_fields:
            raise ValidationError(
                f"USPS plugin requires the following configuration fields to be activated: {', '.join(missing_fields)}"
            )

    def _get_usps_access_token(self):
        """Get OAuth2 access token for new USPS API"""
        cached_token = cache.get("usps_access_token")
        if cached_token:
            return cached_token
        
        use_production = self._get_config_value('use_production', 'USPS_USE_PRODUCTION').lower() == 'true'
        if use_production:
            auth_url = "https://apis.usps.com/oauth2/v3/token"
        else:
            auth_url = "https://apis-tem.usps.com/oauth2/v3/token"
        
        headers = {"Content-Type": "application/json"}
        data = {
            'client_id': self._get_config_value('client_id', 'USPS_CLIENT_ID'),
            'client_secret': self._get_config_value('client_secret', 'USPS_CLIENT_SECRET'),
            'grant_type': 'client_credentials',
            'scope': 'domestic-prices  oauth2-oidc addresses international-prices  usps:payment_methods openid service-standards-files service-standards locations  usps:MIDs shipments     '
        }

        try:
            response = requests.post(auth_url, headers=headers, json=data, timeout=30)
            response.raise_for_status()
            token_data = response.json()
            access_token = token_data.get("access_token")
            expires_in = token_data.get("expires_in", 3600)
            
            if access_token:
                cache.set("usps_access_token", access_token, expires_in - 60)
                
            return access_token
        except Exception as e:
            logger.error(f"USPS token error: {e}")
            return None

    def _get_usps_api_base_url(self):
        """Get USPS API base URL"""
        use_production = self._get_config_value('use_production', 'USPS_USE_PRODUCTION').lower() == 'true'
        if use_production:
            return "https://apis.usps.com"
        else:
            return "https://apis-tem.usps.com"

    def _convert_inches_to_cm(self, inches_value):
        """Convert inches to centimeters (1 inch = 2.54 cm)"""
        if not inches_value:
            return 0.0
        try:
            return float(inches_value) * 2.54
        except (ValueError, TypeError):
            return 0.0

    def _convert_cm_to_inches(self, cm_value):
        """Convert centimeters to inches (1 cm = 0.393701 inches)"""
        if not cm_value:
            return 0.0
        try:
            return float(cm_value) * 0.393701
        except (ValueError, TypeError):
            return 0.0

    def _convert_kg_to_lbs(self, kg_value):
        """Convert kilograms to pounds (1 kg = 2.20462 lbs)"""
        if not kg_value:
            return 0.0
        try:
            return float(kg_value) * 2.20462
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

    def _fits_in_usps_box(self, item: Dict, box_type: str, box_dict: Dict) -> bool:
        """Check if item fits in specified USPS box"""
        if box_type not in box_dict:
            return False
            
        box = box_dict[box_type]
        
        # Convert weight from kg to lbs for USPS
        item_weight_lbs = self._convert_kg_to_lbs(item['weight'])
        if item_weight_lbs > box['max_weight_lbs']:
            return False
        
        item_dims = sorted([item['length'], item['width'], item['height']], reverse=True)
        box_dims = sorted([box['length'], box['width'], box['height']], reverse=True)
        
        return all(item_dim <= box_dim for item_dim, box_dim in zip(item_dims, box_dims))

    def _find_best_usps_box(self, item: Dict) -> Optional[tuple]:
        """Find the smallest USPS flat rate box that fits the item"""
        suitable_boxes = []
        
        logger.info(f"Finding best USPS box for item: {item['length']:.2f}x{item['width']:.2f}x{item['height']:.2f} cm, {item['weight']:.2f} kg")
        
        # Check Priority Mail Express boxes first (faster service)
        for box_type in self.USPS_PRIORITY_EXPRESS_BOXES:
            box_info = self.USPS_PRIORITY_EXPRESS_BOXES[box_type]
            fits = self._fits_in_usps_box(item, box_type, self.USPS_PRIORITY_EXPRESS_BOXES)
            
            if fits:
                volume = box_info['length'] * box_info['width'] * box_info['height']
                suitable_boxes.append((box_type, volume, 'Priority Mail Express'))
        
        # Check Priority Mail boxes
        for box_type in self.USPS_PRIORITY_BOXES:
            box_info = self.USPS_PRIORITY_BOXES[box_type]
            fits = self._fits_in_usps_box(item, box_type, self.USPS_PRIORITY_BOXES)
            
            if fits:
                volume = box_info['length'] * box_info['width'] * box_info['height']
                suitable_boxes.append((box_type, volume, 'Priority Mail'))
        
        if not suitable_boxes:
            logger.info("❌ No USPS flat rate box can fit this item")
            return None
        
        # Sort by volume (smallest first)
        suitable_boxes.sort(key=lambda x: x[1])
        selected = suitable_boxes[0]
        logger.info(f"✅ Selected smallest suitable box: {selected[0]} ({selected[2]})")
        return selected

    def _package_items_smart(self, checkout) -> tuple[str, Dict]:
        """Smart packaging algorithm that determines best packaging type and dimensions (matches FedEx/UPS logic)"""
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

            # === normalize per-item orientation so L >= W >= H (matches FedEx/UPS logic) ===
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

        # --- USPS flat rate boxes check (similar to FedEx One Rate) ---
        if total_weight_kg <= 31.75:  # ~70 lb (USPS max flat rate weight)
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

            best_box_result = self._find_best_usps_box(combined_item)
            if best_box_result:
                box_type, _, service_type = best_box_result
                if service_type == 'Priority Mail Express':
                    box_info = self.USPS_PRIORITY_EXPRESS_BOXES[box_type]
                else:
                    box_info = self.USPS_PRIORITY_BOXES[box_type]
                return box_type, {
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

        # ceil to whole cm and clamp to USPS max 108 in (274 cm)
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

    def _calculate_package_dimensions(self, checkout):
        """Legacy method - calls smart packaging and returns dimensions only"""
        packaging_type, dims = self._package_items_smart(checkout)

        # Convert to inches for USPS API
        if dims["units"] == "CM":
            return {
                "length": int(self._convert_cm_to_inches(dims["length"])),
                "width": int(self._convert_cm_to_inches(dims["width"])),
                "height": int(self._convert_cm_to_inches(dims["height"])),
                "units": "IN"
            }
        return dims

    def _is_domestic_shipping(self, address):
        """Check if shipping is domestic (US to US)"""
        return address.country.code == 'US'

    def _get_usps_rates(self, address, weight_kg, packaging_type, package_dimensions, checkout=None, warehouse=None):
        """Get USPS shipping rates using batch API call"""

        token = self._get_usps_access_token()
        if not token:
            logger.error("No USPS access token available")
            return []

        # Get origin ZIP from warehouse data
        shipper_from_warehouse = self._get_shipper_from_warehouse(checkout)
        if not shipper_from_warehouse:
            logger.error("No warehouse information found for USPS rate request - cannot determine origin ZIP")
            raise RuntimeError("USPS shipping requires warehouse address information. Please ensure proper warehouse allocation.")

        origin_zip = shipper_from_warehouse["address"].get("postalCode")
        if not origin_zip:
            logger.error("Warehouse postal code is missing")
            raise RuntimeError("Warehouse must have a postal code for USPS shipping")

        weight_lbs = self._convert_kg_to_lbs(weight_kg)

        # Convert package dimensions to inches for USPS API with minimum dimensions
        if package_dimensions["units"] == "CM":
            package_dims = {
                "length": max(6, int(self._convert_cm_to_inches(package_dimensions["length"]))),
                "width": max(4, int(self._convert_cm_to_inches(package_dimensions["width"]))),
                "height": max(1, int(self._convert_cm_to_inches(package_dimensions["height"]))),
                "units": "IN"
            }
        else:
            package_dims = {
                "length": max(6, int(package_dimensions["length"])),
                "width": max(4, int(package_dimensions["width"])),
                "height": max(1, int(package_dimensions["height"])),
                "units": "IN"
            }

        base_url = self._get_usps_api_base_url()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}"
        }

        if self._is_domestic_shipping(address):
            return self._get_domestic_rates(headers, base_url, address, weight_lbs, package_dims, origin_zip, checkout)
        else:
            return self._get_international_rates(headers, base_url, address, weight_lbs, package_dims, origin_zip, checkout)

    def _get_domestic_rates(self, headers, base_url, address, weight_lbs, package_dims, origin_zip, checkout=None):
        """Get all domestic rates using shipping options API"""
        payload = {
            "pricingOptions": [{
                "priceType": "RETAIL"
            }],
            "originZIPCode": origin_zip,
            "destinationZIPCode": address.postal_code,
            "destinationEntryFacilityType": "NONE",
            "packageDescription": {
                "weight": round(weight_lbs, 1),
                "length": package_dims['length'],
                "width": package_dims['width'],
                "height": package_dims['height'],
                "mailClass": "ALL"  # Request all available mail classes
            }
        }

        try:
            response = requests.post(
                f"{base_url}/shipments/v3/options/search",
                json=payload,
                headers=headers,
                timeout=30
            )
            
            if response.status_code == 200:
                data = response.json()
                options = data.get('pricingOptions', [{}])[0].get('shippingOptions', [])
                logger.info(f"USPS domestic options: {len(options)} found")
                return self._parse_shipping_options(options, checkout)
            else:
                logger.warning(f"USPS domestic API returned {response.status_code}: {response.text}")
                return self._get_fallback_rates(headers, base_url, address, weight_lbs, package_dims, origin_zip, checkout)

        except Exception as e:
            logger.error(f"USPS domestic API error: {e}")
            return self._get_fallback_rates(headers, base_url, address, weight_lbs, package_dims, origin_zip, checkout)

    def _format_service_name(self, mail_class: str) -> tuple[str, str]:
        """Format service name and return both original and display versions"""
        if not mail_class:
            return 'SERVICE', 'Service'

        # Convert underscores to spaces and title case
        base_service_name = mail_class.replace('_', ' ').title()

        # Check if it already contains USPS/Usps/usps
        contains_usps = any(x in base_service_name.upper() for x in ['USPS', 'USPS'])

        if contains_usps:
            display_name = base_service_name
        else:
            display_name = f"Usps {base_service_name}"

        return mail_class, display_name

    def _parse_shipping_options(self, options, checkout=None):
        """Parse shipping options from API response"""
        services = []

        for option in options:
            mail_class = option.get('mailClass')
            rate_options = option.get('rateOptions', [])

            if rate_options:
                price = Decimal(str(rate_options[0].get('totalBasePrice', 0)))

                # Apply shipping calculation adjustments
                if checkout:
                    subtotal = checkout.subtotal.gross.amount
                    base_charge = Decimal(self._get_config_value('base_charges', '0') or '0')
                    percentage_charge = Decimal(self._get_config_value('percentage_charge', '0') or '0')
                    minimum_charge = Decimal(self._get_config_value('minimum_charge', '0') or '0')

                    # Formula: max(base_charge + usps_rate + (subtotal × percentage_charge/100), minimum_charge)
                    adjusted_amount = base_charge + price + (subtotal * percentage_charge / 100)
                    final_amount = max(adjusted_amount, minimum_charge)
                    price = final_amount

                original_service_type, display_service_name = self._format_service_name(mail_class)

                services.append({
                    "service_type": original_service_type,
                    "service_name": display_service_name,
                    "original_service_type": original_service_type,  # Store original for API calls
                    "rate": Money(price, "USD")
                })

        return services

    def _get_international_rates(self, headers, base_url, address, weight_lbs, package_dims, origin_zip, checkout=None):
        """Get international rates using shipments API"""
        payload = {
            "pricingOptions": [{
                "priceType": "RETAIL"
            }],
            "originZIPCode": origin_zip,
            "destinationCountryCode": address.country.code,
            "packageDescription": {
                "weight": round(weight_lbs, 1),
                "length": package_dims['length'],
                "width": package_dims['width'],
                "height": package_dims['height'],
                "mailClass": "ALL"
            }
        }
        
        if address.postal_code:
            payload["foreignPostalCode"] = address.postal_code

        try:
            response = requests.post(
                f"{base_url}/shipments/v3/options/search",
                json=payload,
                headers=headers,
                timeout=30
            )
            
            logger.info(f"International API response: {response.status_code}")
            if response.status_code != 200:
                logger.warning(f"International API error: {response.text}")
                return []
            
            data = response.json()
            options = data.get('pricingOptions', [{}])[0].get('shippingOptions', [])
            return self._parse_shipping_options(options, checkout)

        except Exception as e:
            logger.error(f"International API error: {e}")
            return []

    def _get_fallback_rates(self, headers, base_url, address, weight_lbs, package_dims, origin_zip, checkout=None):
        """Fallback to individual rate calls using concurrent requests"""
        import concurrent.futures

        mail_classes = ["USPS_GROUND_ADVANTAGE", "PRIORITY_MAIL", "PRIORITY_MAIL_EXPRESS"]
        if weight_lbs <= 1:
            mail_classes.insert(0, "FIRST_CLASS_MAIL")

        def get_rate(mail_class):
            payload = {
                "originZIPCode": origin_zip,
                "destinationZIPCode": address.postal_code,
                "weight": round(weight_lbs, 1),
                "length": package_dims['length'],
                "width": package_dims['width'],
                "height": package_dims['height'],
                "mailClass": mail_class,
                "processingCategory": "MACHINABLE",
                "rateIndicator": "SP",
                "destinationEntryFacilityType": "NONE",
                "priceType": "RETAIL"
            }
            
            try:
                response = requests.post(
                    f"{base_url}/prices/v3/base-rates/search",
                    json=payload,
                    headers=headers,
                    timeout=30
                )

                if response.status_code == 200:
                    data = response.json()
                    if "totalBasePrice" in data:
                        original_service_type, display_service_name = self._format_service_name(mail_class)
                        return {
                            "service_type": original_service_type,
                            "service_name": display_service_name,
                            "original_service_type": original_service_type,
                            "rate": Money(Decimal(str(data["totalBasePrice"])), "USD")
                        }
            except Exception as e:
                logger.error(f"Fallback rate failed for {mail_class}: {e}")
            return None

        services = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            future_to_class = {executor.submit(get_rate, mail_class): mail_class for mail_class in mail_classes}
            
            for future in concurrent.futures.as_completed(future_to_class):
                result = future.result()
                if result:
                    services.append(result)

        return services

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
        """Format warehouse object as USPS shipper information"""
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

    def _predict_multi_warehouse_allocation(self, checkout):
        """Predict multi-warehouse allocation using Saleor's exact allocation strategy"""
        logger.debug(f"USPS: Starting multi-warehouse allocation prediction for checkout {getattr(checkout, 'token', 'unknown')}")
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

            logger.debug(f"USPS: Multi-warehouse allocation prediction result: {len(warehouse_allocations)} warehouses involved")
            for wh_id, allocations in warehouse_allocations.items():
                total_items = sum(a['quantity'] for a in allocations)
                logger.debug(f"USPS: Warehouse {wh_id} allocated {total_items} items across {len(allocations)} variant allocations")
            return dict(warehouse_allocations)

        except Exception as e:
            logger.exception(f"USPS: Failed to predict multi-warehouse allocation: {e}")
            return {}

    def _group_items_by_warehouse(self, warehouse_allocations):
        """Group items by warehouse and calculate packaging for each group"""
        warehouse_groups = {}

        for warehouse_id, allocations in warehouse_allocations.items():
            # Build checkout-like object for this warehouse's items
            warehouse_lines = []
            total_weight = 0

            for allocation in allocations:
                line = allocation['line']
                quantity = allocation['quantity']
                variant = allocation['variant']

                # Create a mock line object for packaging calculation
                class MockLine:
                    def __init__(self, variant, quantity):
                        self.variant = variant
                        self.quantity = quantity

                warehouse_lines.append(MockLine(variant, quantity))

                # Calculate weight for this allocation
                if variant.weight:
                    variant_weight = variant.weight
                    if hasattr(variant_weight, 'value'):
                        weight_value = float(variant_weight.value)
                        if hasattr(variant_weight, 'unit') and 'g' in str(variant_weight.unit):
                            weight_value = weight_value / 1000
                    else:
                        weight_value = float(variant_weight)
                    total_weight += quantity * weight_value
                else:
                    total_weight += quantity * 0.1  # Default weight

            # Calculate packaging for this warehouse using existing smart packaging logic
            class MockCheckout:
                def __init__(self, lines):
                    self.lines = MockLineManager(lines)

            class MockLineManager:
                def __init__(self, lines):
                    self._lines = lines

                def all(self):
                    return self._lines

            mock_checkout = MockCheckout(warehouse_lines)
            packaging_type, package_dimensions = self._package_items_smart(mock_checkout)

            warehouse_groups[warehouse_id] = {
                'allocations': allocations,
                'total_weight_kg': max(total_weight, 0.1),
                'packaging_type': packaging_type,
                'package_dimensions': package_dimensions,
                'warehouse_name': allocations[0]['warehouse_name'] if allocations else f'Warehouse {warehouse_id}'
            }

        return warehouse_groups

    def _get_rates_for_warehouse_groups(self, checkout, warehouse_groups):
        """Get USPS rates for each warehouse group"""
        rates_by_warehouse = {}

        for warehouse_id, group_info in warehouse_groups.items():
            try:
                # Get warehouse object for shipper info
                from saleor.warehouse.models import Warehouse
                warehouse = Warehouse.objects.get(id=warehouse_id)
                logger.debug(f"USPS: Getting rates for warehouse '{warehouse.name}' (ID: {warehouse_id}) with weight {group_info['total_weight_kg']}kg")

                # Create mock checkout with warehouse-specific shipper for rate calculation
                class MockCheckoutForRates:
                    def __init__(self, original_checkout, warehouse):
                        self.shipping_address = original_checkout.shipping_address
                        self.warehouse = warehouse

                mock_checkout = MockCheckoutForRates(checkout, warehouse)

                rates = self._get_usps_rates(
                    checkout.shipping_address,
                    group_info['total_weight_kg'],
                    group_info['packaging_type'],
                    group_info['package_dimensions'],
                    checkout=mock_checkout
                )
                logger.debug(f"USPS: Retrieved {len(rates)} rates for warehouse '{warehouse.name}' (ID: {warehouse_id})")

                rates_by_warehouse[warehouse_id] = {
                    'rates': rates,
                    'warehouse_name': group_info['warehouse_name'],
                    'packaging_type': group_info['packaging_type'],
                    'package_dimensions': group_info['package_dimensions'],
                    'total_weight_kg': group_info['total_weight_kg']
                }

            except Exception as e:
                logger.error(f"USPS: Failed to get rates for warehouse {warehouse_id}: {e}")
                rates_by_warehouse[warehouse_id] = {
                    'rates': [],
                    'warehouse_name': group_info['warehouse_name'],
                    'packaging_type': group_info['packaging_type'],
                    'package_dimensions': group_info['package_dimensions'],
                    'total_weight_kg': group_info['total_weight_kg']
                }

        return rates_by_warehouse

    def _aggregate_rates_by_service(self, rates_by_warehouse):
        """Aggregate rates across warehouses by service type"""
        service_aggregates = defaultdict(lambda: {
            'total_cost': Decimal('0'),
            'currency': 'USD',
            'warehouses': [],
            'service_name': '',
            'original_service_type': ''
        })

        # Sum rates by service type across all warehouses
        for warehouse_id, warehouse_data in rates_by_warehouse.items():
            warehouse_name = warehouse_data['warehouse_name']

            for rate in warehouse_data['rates']:
                service_type = rate['service_type']
                service_name = rate['service_name']
                original_service_type = rate.get('original_service_type', service_type)
                rate_amount = rate['rate']

                service_aggregates[service_type]['total_cost'] += rate_amount.amount
                service_aggregates[service_type]['currency'] = rate_amount.currency
                service_aggregates[service_type]['service_name'] = service_name
                service_aggregates[service_type]['original_service_type'] = original_service_type
                service_aggregates[service_type]['warehouses'].append({
                    'warehouse_id': warehouse_id,
                    'warehouse_name': warehouse_name,
                    'cost': rate_amount.amount,
                    'packaging_type': warehouse_data['packaging_type'],
                    'package_dimensions': warehouse_data['package_dimensions'],
                    'total_weight_kg': warehouse_data['total_weight_kg']
                })

        # Convert to list format
        aggregated_rates = []
        for service_type, data in service_aggregates.items():
            aggregated_rates.append({
                'service_type': service_type,
                'service_name': data['service_name'],
                'original_service_type': data['original_service_type'],
                'rate': Money(data['total_cost'], data['currency']),
                'warehouse_breakdown': data['warehouses']
            })

        return aggregated_rates

    def _create_shipments_for_warehouses(self, order, selected_service_type: str, snapshot):
        """Create multiple USPS shipments for multi-warehouse orders"""
        logger.debug(f"USPS: Creating shipments for multi-warehouse order {order.id}")
        # Get the aggregated rate breakdown for this service
        aggregated_rates = snapshot.get('aggregated_rates', {})
        service_info = aggregated_rates.get(selected_service_type)
        logger.debug(f"USPS: Parsed service type '{selected_service_type}' for multi-warehouse shipments")

        if not service_info:
            raise RuntimeError(f"No rate information found for USPS service {selected_service_type}")

        warehouse_breakdown = service_info.get('warehouse_breakdown', [])
        shipment_results = []

        for warehouse_info in warehouse_breakdown:
            try:
                warehouse_id = warehouse_info['warehouse_id']
                warehouse_name = warehouse_info['warehouse_name']
                packaging_type = warehouse_info['packaging_type']
                package_dimensions = warehouse_info['package_dimensions']
                total_weight_kg = warehouse_info['total_weight_kg']

                # Get warehouse object for shipper information
                from saleor.warehouse.models import Warehouse
                warehouse = Warehouse.objects.get(id=warehouse_id)

                # Convert weight to lbs and dimensions to inches with minimums
                weight_lbs = self._convert_kg_to_lbs(total_weight_kg)
                if package_dimensions["units"] == "CM":
                    package_dims_in = {
                        "length": max(6, int(self._convert_cm_to_inches(package_dimensions["length"]))),
                        "width": max(4, int(self._convert_cm_to_inches(package_dimensions["width"]))),
                        "height": max(1, int(self._convert_cm_to_inches(package_dimensions["height"]))),
                        "units": "IN"
                    }
                else:
                    package_dims_in = {
                        "length": max(6, int(package_dimensions["length"])),
                        "width": max(4, int(package_dimensions["width"])),
                        "height": max(1, int(package_dimensions["height"])),
                        "units": "IN"
                    }

                # Create individual shipment for this warehouse
                logger.debug(f"USPS: Creating shipment for warehouse {warehouse_id} with weight {total_weight_kg}kg")
                result = self._create_usps_shipment_with_warehouse(
                    order=order,
                    weight_lbs=weight_lbs,
                    package_dims=package_dims_in,
                    warehouse=warehouse,
                    original_service_type=service_info.get('original_service_type', selected_service_type)
                )
                logger.debug(f"USPS: Successfully created shipment for warehouse {warehouse_id}")

                result['warehouse_id'] = warehouse_id
                result['warehouse_name'] = warehouse_name
                shipment_results.append(result)

            except Exception as e:
                logger.error(f"Failed to create USPS shipment for warehouse {warehouse_id}: {e}")
                continue

        return shipment_results

    def _create_multi_warehouse_fulfillments(self, order, shipment_results, warehouse_groups):
        """Create separate fulfillments for each warehouse with tracking numbers"""
        logger.debug(f"USPS: Creating multi-warehouse fulfillments for order {order.id} with {len(shipment_results)} shipments")
        try:
            from saleor.order.actions import OrderFulfillmentLineInfo, create_fulfillments
            from saleor.plugins.manager import get_plugins_manager
            from saleor.site.models import SiteSettings
            from collections import defaultdict
            from uuid import UUID

            manager = get_plugins_manager(allow_replica=False)
            site_settings = SiteSettings.objects.first()

            if not site_settings:
                logger.error(f"No site settings found for USPS multi-warehouse order {order.id} fulfillment")
                return

            # Create fulfillment for each warehouse that has a successful shipment
            for shipment_result in shipment_results:
                warehouse_id = shipment_result.get('warehouse_id')
                tracking_numbers = shipment_result.get('tracking_numbers', [])

                if not tracking_numbers:
                    logger.warning(f"No tracking number for warehouse {warehouse_id} in USPS order {order.id}")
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
                    logger.info(f"Created USPS fulfillment for warehouse {warehouse_id} with tracking {tracking_number}")

        except Exception as e:
            logger.exception(f"Failed to create USPS multi-warehouse fulfillments for order {order.id}: {e}")

    def _create_usps_shipment_with_warehouse(
        self,
        order,
        weight_lbs: float,
        package_dims: Dict[str, Any],
        warehouse,
        label_format: str = "PDF",
        original_service_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create USPS shipment with explicit warehouse information"""
        logger.info(f"USPS: Creating shipment using warehouse '{warehouse.name}' (ID: {warehouse.id}) for order {order.id}")
        try:
            # Get shipper info from the specific warehouse
            shipper = self._get_shipper_from_warehouse(order, warehouse)
            if not shipper:
                logger.error(f"USPS: Cannot get shipper information from warehouse '{warehouse.name}' (ID: {warehouse.id})")
                raise RuntimeError(f"Cannot get shipper information from warehouse {warehouse.id}")
            logger.debug(f"USPS: Retrieved shipper information from warehouse '{warehouse.name}'")

            # Use existing shipment creation logic but with warehouse-specific shipper
            return self._create_usps_shipment_internal(
                order=order,
                weight_lbs=weight_lbs,
                package_dims=package_dims,
                warehouse_shipper=shipper,
                label_format=label_format,
                original_service_type=original_service_type
            )
        except Exception as e:
            logger.error(f"USPS: Failed to create shipment with warehouse '{warehouse.name}' (ID: {warehouse.id}): {e}")
            raise

    def _create_usps_shipment(
        self,
        order,
        weight_lbs: float,
        package_dims: Dict[str, Any],
        label_format: str = "PDF",
        original_service_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create USPS shipment and generate label - single warehouse version"""
        # Get shipper from warehouse (required)
        shipper_from_warehouse = self._get_shipper_from_warehouse(order)
        if not shipper_from_warehouse:
            logger.error("No warehouse information found for USPS shipment - cannot create shipper configuration")
            raise RuntimeError("USPS shipping requires warehouse address information. Please ensure the order has proper warehouse allocation.")

        return self._create_usps_shipment_internal(
            order=order,
            weight_lbs=weight_lbs,
            package_dims=package_dims,
            warehouse_shipper=shipper_from_warehouse,
            label_format=label_format,
            original_service_type=original_service_type
        )

    def _create_usps_shipment_internal(
        self,
        order,
        weight_lbs: float,
        package_dims: Dict[str, Any],
        warehouse_shipper: Dict[str, Any],
        label_format: str = "PDF",
        original_service_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Internal USPS shipment creation with explicit shipper"""
        logger.debug(f"USPS: Creating shipment for order {order.id} with weight {weight_lbs}lbs")
        token = self._get_usps_access_token()
        if not token:
            raise RuntimeError("USPS OAuth token unavailable")

        base_url = self._get_usps_api_base_url()

        # Determine if this is domestic or international shipping
        to = order.shipping_address
        is_domestic = to.country.code == 'US'

        # Use original service type for API calls (uppercase with underscores)
        api_service_type = original_service_type.upper().replace(' ', '_') if original_service_type else "PRIORITY_MAIL"
        logger.debug(f"USPS: Using service type '{api_service_type}' for shipment API call")

        if is_domestic:
            logger.debug(f"USPS: Creating domestic shipment for order {order.id}")
            url = f"{base_url}/labels/v3/label"
            return self._create_domestic_shipment(url, order, api_service_type, weight_lbs, package_dims, label_format, token, warehouse_shipper)
        else:
            logger.debug(f"USPS: Creating international shipment for order {order.id}")
            url = f"{base_url}/international-labels/v3/international-label"
            return self._create_international_shipment(url, order, api_service_type, weight_lbs, package_dims, label_format, token, warehouse_shipper)

    def _create_domestic_shipment(self, url, order, service_type, weight_lbs, package_dims, label_format, token, shipper_from_warehouse):
        """Create domestic USPS shipment using correct payload structure"""
        shipper_address = shipper_from_warehouse["address"]
        shipper_contact = shipper_from_warehouse["contact"]
        to = order.shipping_address

        # Build domestic payload structure based on USPS API documentation
        payload = {
            "fromAddress": {
                "firstName": shipper_contact.get("personName", "").split(" ", 1)[0] if shipper_contact.get("personName") else "",
                "lastName": shipper_contact.get("personName", "").split(" ", 1)[1] if len(shipper_contact.get("personName", "").split(" ", 1)) > 1 else "",
                "streetAddress": shipper_address.get("streetLines", [""])[0] if shipper_address.get("streetLines") else "",
                "secondaryAddress": shipper_address.get("streetLines", ["", ""])[1] if len(shipper_address.get("streetLines", [])) > 1 else "",
                "city": shipper_address.get("city", ""),
                "state": shipper_address.get("stateOrProvinceCode", ""),
                "ZIPCode": shipper_address.get("postalCode", ""),
            },
            "toAddress": {
                "firstName": to.first_name or "",
                "lastName": to.last_name or "",
                "streetAddress": to.street_address_1 or "",
                "secondaryAddress": to.street_address_2 or "",
                "city": to.city or "",
                "state": to.country_area or "",
                "ZIPCode": to.postal_code or "",
            },
            "packageDescription": {
                "mailClass": service_type,
                "rateIndicator": "SP",
                "weightUOM": "lb",
                "weight": round(weight_lbs, 1),
                "dimensionsUOM": "in",
                "length": package_dims["length"],
                "height": package_dims["height"],
                "width": package_dims["width"],
                "processingCategory": "MACHINABLE",
                "mailingDate": self._get_current_date(),
                "extraServices": [],
                "destinationEntryFacilityType": "NONE"
            }
        }

        return self._send_label_request(url, payload, token, "domestic")

    def _create_international_shipment(self, url, order, service_type, weight_lbs, package_dims, label_format, token, shipper_from_warehouse):
        """Create international USPS shipment using correct payload structure"""
        shipper_address = shipper_from_warehouse["address"]
        shipper_contact = shipper_from_warehouse["contact"]
        to = order.shipping_address

        # Build international payload structure based on USPS API documentation
        payload = {
            "imageInfo": {
                "imageType": "LABEL_BROKER",
                "labelType": "4X6LABEL",
                "holdForManifest": False,
                "suppressPostage": False
            },
            "fromAddress": {
                "firstName": shipper_contact.get("personName", "").split(" ", 1)[0] if shipper_contact.get("personName") else "",
                "lastName": shipper_contact.get("personName", "").split(" ", 1)[1] if len(shipper_contact.get("personName", "").split(" ", 1)) > 1 else "",
                "streetAddress": shipper_address.get("streetLines", [""])[0] if shipper_address.get("streetLines") else "",
                "secondaryAddress": shipper_address.get("streetLines", ["", ""])[1] if len(shipper_address.get("streetLines", [])) > 1 else "",
                "city": shipper_address.get("city", ""),
                "state": shipper_address.get("stateOrProvinceCode", ""),
                "ZIPCode": shipper_address.get("postalCode", ""),
                "firm": shipper_contact.get("companyName", ""),
                "phone": shipper_contact.get("phoneNumber", ""),
                "email": shipper_contact.get("emailAddress", ""),
                "ignoreBadAddress": True
            },
            "senderAddress": {
                "firstName": shipper_contact.get("personName", "").split(" ", 1)[0] if shipper_contact.get("personName") else "",
                "lastName": shipper_contact.get("personName", "").split(" ", 1)[1] if len(shipper_contact.get("personName", "").split(" ", 1)) > 1 else "",
                "streetAddress": shipper_address.get("streetLines", [""])[0] if shipper_address.get("streetLines") else "",
                "secondaryAddress": shipper_address.get("streetLines", ["", ""])[1] if len(shipper_address.get("streetLines", [])) > 1 else "",
                "city": shipper_address.get("city", ""),
                "state": shipper_address.get("stateOrProvinceCode", ""),
                "ZIPCode": shipper_address.get("postalCode", ""),
                "firm": shipper_contact.get("companyName", ""),
                "phone": shipper_contact.get("phoneNumber", ""),
                "email": shipper_contact.get("emailAddress", ""),
                "ignoreBadAddress": True
            },
            "toAddress": {
                "firstName": to.first_name or "",
                "lastName": to.last_name or "",
                "streetAddress": to.street_address_1 or "",
                "secondaryAddress": to.street_address_2 or "",
                "city": to.city or "",
                "postalCode": to.postal_code or "",
                "province": to.country_area or "",
                "country": to.country.name,
                "countryISOAlpha2Code": to.country.code,
                "firm": getattr(to, 'company_name', '') or "",
                "phone": str(getattr(to, 'phone', '')) or ""
            },
            "packageDescription": {
                "weightUOM": "lb",
                "weight": round(weight_lbs, 1),
                "dimensionsUOM": "in",
                "length": package_dims["length"],
                "height": package_dims["height"],
                "width": package_dims["width"],
                "mailClass": service_type,
                "rateIndicator": "E4",
                "processingCategory": "MACHINABLE",
                "destinationEntryFacilityType": "NONE",
                "mailingDate": self._get_current_date(),
                "extraServices": []
            },
            "customsForm": {
                "customsContentType": "MERCHANDISE",
                "AESITN": "NO EEI 30.37(a)",
                "contents": [
                    {
                        "itemDescription": "Merchandise",
                        "itemQuantity": 1,
                        "itemValue": 1,
                        "itemTotalValue": 1,
                        "weightUOM": "lb",
                        "itemWeight": round(weight_lbs, 4),
                        "itemTotalWeight": round(weight_lbs, 4),
                        "countryofOrigin": "US"
                    }
                ]
            }
        }

        return self._send_label_request(url, payload, token, "international")

    def _get_current_date(self):
        """Get current date in YYYY-MM-DD format for USPS API"""
        from datetime import datetime
        return datetime.now().strftime("%Y-%m-%d")

    def _send_label_request(self, url, payload, token, shipment_type):
        """Send label creation request to USPS API"""
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        }

        logger.info(f"USPS {shipment_type} label API payload: {json.dumps(payload, indent=2, default=str)}")

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=60)
            logger.info(f"USPS {shipment_type} label API response status: {response.status_code}")
            logger.info(f"USPS {shipment_type} label API response text: {response.text}")

            if response.status_code != 200:
                logger.error(f"USPS {shipment_type} label API returned status {response.status_code}")
                try:
                    error_data = response.json()
                    logger.error(f"USPS {shipment_type} label API error response: {json.dumps(error_data, indent=2)}")
                except:
                    logger.error(f"USPS {shipment_type} label API error response (not JSON): {response.text}")
                raise RuntimeError(f"USPS {shipment_type} shipment creation failed: {response.text}")

            data = response.json()

            # Extract label and tracking information from response
            tracking_number = data.get("trackingNumber")
            label_image = data.get("labelImage")  # Base64 encoded

            result = {
                "shipment_id": tracking_number,
                "tracking_numbers": [tracking_number] if tracking_number else [],
                "labels": []
            }

            if label_image:
                import base64
                try:
                    label_bytes = base64.b64decode(label_image)
                    result["labels"].append({
                        "tracking": tracking_number,
                        "bytes": label_bytes,
                        "format": "PDF"  # Default format
                    })
                except Exception as e:
                    logger.error(f"Failed to decode USPS label: {e}")

            return result

        except Exception as e:
            logger.error(f"USPS {shipment_type} label API request failed: {e}")
            raise

    def create_shipment(
        self,
        order,
        selected_method_id: str,
        label_format: str = "PDF",
        snapshot_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Create a USPS shipment/label using order data.
        selected_method_id: the id returned in get_shipping_methods_for_checkout
        label_format: "PDF" | "PNG" | "ZPL"
        """
        service_type = self._parse_service_from_method_id(selected_method_id)

        # Load snapshot from cache using checkout token (same as FedEx)
        snap = snapshot_override
        if not snap:
            cache_key = self._get_cache_key(order)
            if cache_key:
                snap = cache.get(cache_key)

        if not snap:
            snap = self._create_snapshot_from_order(order)
            if not snap:
                raise RuntimeError(
                    "USPS rate snapshot not found and could not be created from order data. "
                    "Unable to determine shipping details for USPS shipment."
                )

        # Get package details from snapshot
        weight_lbs = float(snap.get("weight_lbs", 0.1))
        package_dims = snap.get("package_dims", {"length": 12, "width": 8, "height": 6, "units": "IN"})

        # Get original service type for API call
        original_service_type = None
        if "rates_by_service" in snap:
            rate_info = snap["rates_by_service"].get(service_type, {})
            original_service_type = rate_info.get("original_service_type")

        return self._create_usps_shipment(order, weight_lbs, package_dims, label_format, original_service_type)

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
            weight_lbs = self._convert_kg_to_lbs(total_weight_kg)

            # Convert dimensions to inches for USPS
            if package_dimensions["units"] == "CM":
                package_dims_in = {
                    "length": int(self._convert_cm_to_inches(package_dimensions["length"])),
                    "width": int(self._convert_cm_to_inches(package_dimensions["width"])),
                    "height": int(self._convert_cm_to_inches(package_dimensions["height"])),
                    "units": "IN"
                }
            else:
                package_dims_in = package_dimensions

            snapshot = {
                "packaging_type": packaging_type,
                "weight_lbs": weight_lbs,
                "package_dims": package_dims_in,
            }

            return snapshot

        except Exception:
            return None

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

            # Normalize per-item orientation so L >= W >= H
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

        # USPS flat rate boxes check
        if total_weight_kg <= 31.75:  # ~70 lb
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

            best_box_result = self._find_best_usps_box(combined_item)
            if best_box_result:
                box_type, _, service_type = best_box_result
                if service_type == 'Priority Mail Express':
                    box_info = self.USPS_PRIORITY_EXPRESS_BOXES[box_type]
                else:
                    box_info = self.USPS_PRIORITY_BOXES[box_type]
                return box_type, {
                    "length": int(box_info["length"]),
                    "width":  int(box_info["width"]),
                    "height": int(box_info["height"]),
                    "units": "CM",
                }

        # Fallback: YOUR_PACKAGING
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

    def _parse_service_from_method_id(self, method_id: str) -> str:
        """Parse service type from method ID"""
        try:
            _type, raw = graphene.Node.from_global_id(method_id)
            method_id = raw
        except Exception:
            pass
        svc = method_id.split(":", 1)[-1]
        return svc.upper()

    def _calculate_package_dimensions_for_order(self, order):
        """Calculate package dimensions for order (similar to checkout logic)"""
        if not order:
            return {"length": 12, "width": 12, "height": 6, "units": "IN"}

        # For simplicity, use default dimensions for orders
        # In a real implementation, you might want to recreate the full dimension logic
        return {"length": 12, "width": 8, "height": 6, "units": "IN"}

    def _get_cache_key(self, checkout_or_order):
        """Get cache key using checkout token"""
        if hasattr(checkout_or_order, 'token'):
            return f"usps_snapshot_{checkout_or_order.token}"
        elif hasattr(checkout_or_order, 'checkout_token'):
            return f"usps_snapshot_{checkout_or_order.checkout_token}"
        return None

    def _cache_rate_snapshot(
        self,
        checkout,
        weight_lbs: float,
        package_dims: Dict[str, Any],
        rates: List[Dict[str, Any]],
        packaging_type: str = None,
    ) -> None:
        """Store snapshot using checkout token as key"""
        cache_key = self._get_cache_key(checkout)
        if not cache_key:
            return

        by_code = {
            r["service_type"]: {
                "service_name": r["service_name"],
                "original_service_type": r.get("original_service_type", r["service_type"]),
                "amount": str(r["rate"].amount),
                "currency": str(r["rate"].currency),
            }
            for r in rates
        }
        snapshot = {
            "weight_lbs": float(weight_lbs),
            "package_dims": package_dims,
            "packaging_type": packaging_type,
            "rates_by_service": by_code,
        }

        # Store in cache for 15 minutes
        cache.set(cache_key, snapshot, timeout=15 * 60)

    def _load_snapshot_from_order(self, order) -> Optional[Dict[str, Any]]:
        """Load snapshot from cache using checkout token"""
        cache_key = self._get_cache_key(order)
        if cache_key:
            return cache.get(cache_key)
        return None

    def _is_usps_shipping_method(self, shipping_name_upper: str) -> bool:
        """Check if the shipping method name indicates it's a USPS method"""
        return 'USPS' in shipping_name_upper

    def _owns_method_id(self, method_id: Optional[str]) -> bool:
        """Check if this plugin owns the method ID"""
        if not method_id:
            return False
        try:
            _type, raw = graphene.Node.from_global_id(method_id)
            method_id = raw
        except Exception:
            pass
        prefix = f"{self.PLUGIN_ID}:"
        return isinstance(method_id, str) and prefix in method_id

    def _get_selected_method_id_from_order(self, order) -> Optional[str]:
        """Get shipping method identifier from order"""
        sel = None
        try:
            # First try to get from metadata
            if hasattr(order, "get_metadata"):
                sel = (order.get_metadata() or {}).get("selected_shipping_method_id") or sel
            if hasattr(order, "get_private_metadata"):
                sel = (order.get_private_metadata() or {}).get("selected_shipping_method_id") or sel

            # If no method ID found, try to use shipping_method_name from order
            if not sel and hasattr(order, 'shipping_method_name') and order.shipping_method_name:
                logger.info(f"No method ID found, attempting to derive from shipping_method_name: {order.shipping_method_name}")
                if self._is_usps_shipping_method(order.shipping_method_name.upper()):
                    # Convert shipping method name to USPS service type
                    service_type = order.shipping_method_name.upper().replace(" ", "_")
                    sel = f"{self.PLUGIN_ID}:{service_type}"
                    logger.info(f"Mapped shipping method name '{order.shipping_method_name}' to service ID: {sel}")

        except Exception as e:
            logger.error(f"Error getting selected method ID from order: {e}")

        return sel

    def _should_handle_order(self, order) -> bool:
        """Check if this order should be handled by USPS plugin"""
        try:
            # Check shipping method name first
            if hasattr(order, 'shipping_method_name') and order.shipping_method_name:
                if self._is_usps_shipping_method(order.shipping_method_name.upper()):
                    logger.info(f"Order {order.id} uses USPS shipping method: {order.shipping_method_name}")
                    return True
                else:
                    logger.info(f"Order {order.id} does not use USPS shipping method: {order.shipping_method_name}")
                    return False

            # Check if we have a method ID that belongs to us
            selected_method_id = self._get_selected_method_id_from_order(order)
            if selected_method_id and self._owns_method_id(selected_method_id):
                logger.info(f"Order {order.id} has USPS method ID: {selected_method_id}")
                return True

            logger.info(f"Order {order.id} does not appear to use USPS shipping")
            return False

        except Exception as e:
            logger.error(f"Error checking if order should be handled by USPS: {e}")
            return False

    def get_shipping_methods_for_checkout(self, checkout, previous_value):
        logger.debug(f"USPS: get_shipping_methods_for_checkout called for checkout {getattr(checkout, 'token', 'unknown')}")
        address = checkout.shipping_address
        if not address:
            logger.debug("USPS: No shipping address found, returning previous value")
            return previous_value or []

        # Check required subtotal condition
        required_subtotal = Decimal(self._get_config_value('required_subtotal', '0') or '0')
        checkout_subtotal = checkout.subtotal.gross.amount
        if checkout_subtotal < required_subtotal:
            logger.debug(f"USPS: Checkout subtotal {checkout_subtotal} is less than required {required_subtotal}, skipping USPS methods")
            return previous_value or []

        # Try multi-warehouse allocation first
        warehouse_allocations = self._predict_multi_warehouse_allocation(checkout)
        logger.debug(f"USPS: Warehouse allocation prediction returned {len(warehouse_allocations)} warehouses")

        if not warehouse_allocations:
            # Fallback to single-warehouse logic
            logger.info("USPS: No warehouse allocations found, falling back to single-warehouse logic")
            return self._get_single_warehouse_shipping_methods(checkout, previous_value)

        # Optimize: If only one warehouse is involved, use single-warehouse logic for efficiency
        if len(warehouse_allocations) == 1:
            warehouse_id = list(warehouse_allocations.keys())[0]
            logger.info(f"USPS: Only one warehouse involved ({warehouse_id}), using optimized single-warehouse logic")
            return self._get_single_warehouse_shipping_methods(checkout, previous_value)

        if len(warehouse_allocations) > 1:
            # Multi-warehouse scenario
            logger.info(f"USPS: Multi-warehouse checkout detected: {len(warehouse_allocations)} warehouses")
            for wh_id in warehouse_allocations.keys():
                logger.debug(f"USPS: Multi-warehouse checkout includes warehouse {wh_id}")

            logger.debug(f"USPS: Grouping items for {len(warehouse_allocations)} warehouses")
            warehouse_groups = self._group_items_by_warehouse(warehouse_allocations)
            logger.debug(f"USPS: Getting rates for {len(warehouse_groups)} warehouse groups")
            rates_by_warehouse = self._get_rates_for_warehouse_groups(checkout, warehouse_groups)
            logger.debug(f"USPS: Aggregating rates from {len(rates_by_warehouse)} warehouses")
            aggregated_rates = self._aggregate_rates_by_service(rates_by_warehouse)
            logger.info(f"USPS: Multi-warehouse scenario resulted in {len(aggregated_rates)} aggregated services")

            usps_methods = []
            for rate in aggregated_rates:
                service_type = rate["service_type"]
                service_name = rate["service_name"]
                rate_amount = rate["rate"]
                external_id = graphene.Node.to_global_id("app", f"{self.PLUGIN_ID}:{service_type.lower()}")

                usps_methods.append(
                    ShippingMethodData(
                        id=external_id,
                        name=service_name,
                        price=rate_amount,
                    )
                )
                logger.info(f"Added USPS multi-warehouse service: {service_name} - {rate_amount}")

            # Cache multi-warehouse snapshot
            try:
                cache_key = self._get_cache_key(checkout)
                if cache_key:
                    snapshot = {
                        "type": "multi_warehouse",
                        "warehouse_groups": warehouse_groups,
                        "rates_by_warehouse": {
                            wh_id: {
                                'rates': [{
                                    'service_type': r['service_type'],
                                    'service_name': r['service_name'],
                                    'original_service_type': r.get('original_service_type', r['service_type']),
                                    'amount': str(r['rate'].amount),
                                    'currency': r['rate'].currency
                                } for r in wh_data['rates']],
                                'warehouse_name': wh_data['warehouse_name'],
                                'packaging_type': wh_data['packaging_type'],
                                'package_dimensions': wh_data['package_dimensions'],
                                'total_weight_kg': wh_data['total_weight_kg']
                            } for wh_id, wh_data in rates_by_warehouse.items()
                        },
                        "aggregated_rates": {
                            r['service_type']: {
                                'service_name': r['service_name'],
                                'original_service_type': r['original_service_type'],
                                'total_cost': float(r['rate'].amount),
                                'currency': r['rate'].currency,
                                'warehouse_breakdown': r['warehouse_breakdown']
                            } for r in aggregated_rates
                        }
                    }
                    cache.set(cache_key, snapshot, timeout=15 * 60)
            except Exception as e:
                logger.warning(f"USPS multi-warehouse snapshot capture failed: {e}")

            return (previous_value or []) + usps_methods

        else:
            # Single warehouse or fallback scenario
            return self._get_single_warehouse_shipping_methods(checkout, previous_value)

    def _get_single_warehouse_shipping_methods(self, checkout, previous_value):
        """Single warehouse or fallback scenario"""
        address = checkout.shipping_address
        if not address:
            return previous_value or []

        logger.info(f"USPS: Single warehouse or fallback scenario")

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

                line_weight = quantity * weight_value
                weight += line_weight
            else:
                logger.info(f"No weight found for variant {variant.id}")

        weight = max(weight, 0.1)  # Minimum weight

        # Calculate package dimensions using smart packaging
        packaging_type, package_dimensions = self._package_items_smart(checkout)

        available_services = self._get_usps_rates(address, weight, packaging_type, package_dimensions, checkout)

        usps_methods = []
        for service in available_services:
            service_type = service["service_type"]
            service_name = service["service_name"]
            rate = service["rate"]
            external_id = graphene.Node.to_global_id("app", f"{self.PLUGIN_ID}:{service_type.lower()}")

            usps_methods.append(
                ShippingMethodData(
                    id=external_id,
                    name=service_name,
                    price=rate,
                )
            )
            logger.info(f"Added USPS service: {service_name} - {rate}")

        if not usps_methods:
            logger.info("No USPS services available for this shipment")

        # Store single warehouse snapshot for later shipment creation
        if available_services:
            try:
                # Convert dimensions to inches for USPS snapshot with minimum dimensions
                weight_lbs = self._convert_kg_to_lbs(weight)
                if package_dimensions["units"] == "CM":
                    package_dims_in = {
                        "length": max(6, int(self._convert_cm_to_inches(package_dimensions["length"]))),
                        "width": max(4, int(self._convert_cm_to_inches(package_dimensions["width"]))),
                        "height": max(1, int(self._convert_cm_to_inches(package_dimensions["height"]))),
                        "units": "IN"
                    }
                else:
                    package_dims_in = {
                        "length": max(6, int(package_dimensions["length"])),
                        "width": max(4, int(package_dimensions["width"])),
                        "height": max(1, int(package_dimensions["height"])),
                        "units": "IN"
                    }

                # Cache single warehouse snapshot
                cache_key = self._get_cache_key(checkout)
                if cache_key:
                    snapshot = {
                        "type": "single_warehouse",
                        "weight_lbs": weight_lbs,
                        "packaging_type": packaging_type,
                        "package_dims": package_dims_in,
                        "rates": available_services,
                    }
                    cache.set(cache_key, snapshot, timeout=15 * 60)
            except Exception as e:
                logger.error(f"Failed to cache USPS single warehouse snapshot: {e}")

        return (previous_value or []) + usps_methods

    def order_fully_paid(self, order, previous_value, **kwargs):
        """
        Create USPS label once the order is fully paid. Only act if this plugin owns
        the selected shipping method and it's a USPS shipping method. Supports both single and multi-warehouse orders.
        """
        try:
            # First check if this order uses USPS shipping
            if not self._should_handle_order(order):
                return previous_value

            selected_method_id = self._get_selected_method_id_from_order(order)

            if not self._owns_method_id(selected_method_id):
                return previous_value

            if selected_method_id is None:
                return previous_value

            # Get cached snapshot to determine if multi-warehouse
            cache_key = self._get_cache_key(order)
            snapshot = None
            if cache_key:
                snapshot = cache.get(cache_key)

            # Also try loading from order metadata if cache miss
            if not snapshot:
                snapshot = self._load_snapshot_from_order(order)

            if not snapshot:
                logger.warning(f"USPS plugin: No snapshot found for order {order.id}, falling back to single shipment")
                # Fall back to single shipment creation
                result = self.create_shipment(order, selected_method_id, label_format="PDF")

                if hasattr(order, "store_value_in_private_metadata"):
                    try:
                        order.store_value_in_private_metadata(items=[
                            (f"{self.PLUGIN_ID}.last_shipment_result", json.dumps(result))
                        ])
                        order.save(update_fields=["private_metadata"])
                    except (TypeError, ValueError):
                        pass

                tracking_numbers = result.get("tracking_numbers", [])
                if tracking_numbers:
                    self._create_order_fulfillment(order, tracking_numbers[0])
                else:
                    logger.error(f"USPS shipment created for order {order.id} but no tracking number received")

                return previous_value

            snapshot_type = snapshot.get('type', 'single_warehouse')

            if snapshot_type == 'multi_warehouse':
                warehouse_groups = snapshot.get('warehouse_groups', {})
                logger.debug(f"USPS: Found {len(warehouse_groups)} warehouse groups for multi-warehouse order {order.id}")

                # Optimize: If only one warehouse, use single-warehouse logic for efficiency
                if len(warehouse_groups) == 1:
                    warehouse_id = list(warehouse_groups.keys())[0]
                    logger.info(f"USPS: Only one warehouse in multi-warehouse snapshot ({warehouse_id}), using single-warehouse logic for order {order.id}")
                    result = self.create_shipment(order, selected_method_id, label_format="PDF")
                    if result:
                        logger.info(f"USPS single shipment created for order {order.id} with tracking: {result.get('tracking_number', 'N/A')}")
                    return previous_value

                logger.info(f"USPS: Creating multi-warehouse shipments for order {order.id}")

                # Extract service type from method ID
                service_type = self._parse_service_from_method_id(selected_method_id)

                # Create multiple shipments for different warehouses
                warehouse_groups = snapshot.get('warehouse_groups', {})
                shipment_results = self._create_shipments_for_warehouses(order, service_type, snapshot)

                # Store all shipment results
                if hasattr(order, "store_value_in_private_metadata") and shipment_results:
                    try:
                        all_results = {
                            'type': 'multi_warehouse',
                            'shipments': shipment_results,
                            'total_shipments': len(shipment_results)
                        }
                        order.store_value_in_private_metadata(items=[
                            (f"{self.PLUGIN_ID}.last_shipment_result", json.dumps(all_results))
                        ])
                        order.save(update_fields=["private_metadata"])
                    except (TypeError, ValueError):
                        pass

                # Create fulfillments for each warehouse
                if shipment_results:
                    self._create_multi_warehouse_fulfillments(order, shipment_results, warehouse_groups)
                else:
                    logger.error(f"USPS multi-warehouse shipments failed for order {order.id}")

            else:
                # Single warehouse scenario
                logger.info(f"USPS: Creating single shipment for order {order.id} with method {selected_method_id}")
                result = self.create_shipment(order, selected_method_id, label_format="PDF", snapshot_override=snapshot)

                if hasattr(order, "store_value_in_private_metadata"):
                    try:
                        order.store_value_in_private_metadata(items=[
                            (f"{self.PLUGIN_ID}.last_shipment_result", json.dumps(result))
                        ])
                        order.save(update_fields=["private_metadata"])
                    except (TypeError, ValueError):
                        pass

                tracking_numbers = result.get("tracking_numbers", [])
                if tracking_numbers:
                    self._create_order_fulfillment(order, tracking_numbers[0])
                else:
                    logger.error(f"USPS shipment created for order {order.id} but no tracking number received")

        except Exception as e:
            logger.exception("%s: order_fully_paid shipment error on order %s: %s",
                             self.PLUGIN_NAME, order.id, e)
        return previous_value

    def _create_order_fulfillment(self, order, tracking_number: str):
        """Create fulfillment for the order with tracking number from USPS shipment"""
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
                logger.error(f"No warehouse allocations found for USPS order {order.id}")
                return

            # Get required objects for fulfillment creation
            manager = get_plugins_manager(allow_replica=False)
            site_settings = SiteSettings.objects.first()

            if not site_settings:
                logger.error(f"No site settings found for USPS order {order.id} fulfillment")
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
            logger.exception(f"Failed to create fulfillment for USPS order {order.id}: {e}")

    def order_created(self, order, previous_value, **kwargs):
        """
        Copy the cached checkout snapshot into order.private_metadata if needed.
        """
        return previous_value
