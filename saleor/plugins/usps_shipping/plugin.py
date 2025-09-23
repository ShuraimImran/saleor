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

logger = logging.getLogger(__name__)


class USPSShippingPlugin(BasePlugin):
    PLUGIN_ID = "plugin.usps.shipping"
    PLUGIN_NAME = "USPS Shipping"
    DEFAULT_ACTIVE = True
    
    DEFAULT_CONFIGURATION = [
        {"name": "client_id", "value": ""},
        {"name": "client_secret", "value": ""},
        {"name": "use_production", "value": "false"},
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

    def _calculate_package_dimensions(self, checkout):
        """Calculate package dimensions based on products in checkout"""
        if not checkout:
            return {
                "length": 12, "width": 12, "height": 6, "units": "IN"
            }
        
        items = []
        total_weight_lbs = 0
        
        all_dimensions = self._get_all_variant_dimensions_bulk(checkout)
        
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
                
                weight_kg = weight_value
            else:
                weight_kg = 0.1
            
            weight_lbs = self._convert_kg_to_lbs(weight_kg)
            total_weight_lbs += weight_lbs * quantity
            
            dimensions_cm = all_dimensions.get(variant.id, {'length': 0, 'width': 0, 'height': 0})
            
            # Use smaller, more realistic default dimensions (small package)
            length_cm = dimensions_cm['length'] or 10.0  # 4 inches
            width_cm = dimensions_cm['width'] or 8.0    # 3 inches  
            height_cm = dimensions_cm['height'] or 5.0  # 2 inches
            
            item = {
                'length': length_cm,
                'width': width_cm,
                'height': height_cm,
                'weight': weight_kg,
                'quantity': quantity,
                'variant_id': variant.id
            }
            items.append(item)
        
        logger.info(f"Total weight: {total_weight_lbs:.2f} lbs")
        
        # Calculate combined dimensions more intelligently
        max_length = 0
        max_width = 0
        total_height = 0
        
        for item in items:
            quantity = item['quantity']
            # Take the largest length and width
            max_length = max(max_length, item['length'])
            max_width = max(max_width, item['width'])
            # Stack heights but with reasonable limits
            total_height += item['height'] * min(quantity, 3)  # Limit stacking
        
        # Apply USPS size limits (130 inches combined length + girth)
        # Convert to inches first
        length_in = self._convert_cm_to_inches(max_length)
        width_in = self._convert_cm_to_inches(max_width)
        height_in = self._convert_cm_to_inches(total_height)
        
        # Ensure minimum dimensions
        length_in = max(6, length_in)
        width_in = max(4, width_in)
        height_in = max(1, height_in)
        
        # Apply USPS maximum limits
        # Max single dimension: 108 inches
        # Max combined length + girth: 130 inches (length + 2*(width + height))
        length_in = min(108, length_in)
        width_in = min(108, width_in)
        height_in = min(108, height_in)
        
        # Check combined length + girth limit
        girth = 2 * (width_in + height_in)
        combined = length_in + girth
        
        if combined > 130:
            # Scale down proportionally
            scale_factor = 130 / combined
            length_in = int(length_in * scale_factor)
            width_in = int(width_in * scale_factor)
            height_in = int(height_in * scale_factor)
        
        # Final bounds check
        length_in = max(6, min(108, int(length_in)))
        width_in = max(4, min(108, int(width_in)))
        height_in = max(1, min(108, int(height_in)))
        
        logger.info(f"Final package dimensions: {length_in}x{width_in}x{height_in} inches")
        
        return {
            "length": length_in,
            "width": width_in, 
            "height": height_in,
            "units": "IN"
        }

    def _is_domestic_shipping(self, address):
        """Check if shipping is domestic (US to US)"""
        return address.country.code == 'US'

    def _get_usps_rates(self, address, weight_kg, checkout=None):
        """Get USPS shipping rates using batch API call"""
        logger.info(f"Requesting USPS rates for weight: {weight_kg} kg")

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
        package_dims = self._calculate_package_dimensions(checkout)

        logger.info(f"Origin ZIP: {origin_zip}")
        logger.info(f"Total weight: {weight_lbs:.2f} lbs")
        logger.info(f"Final package dimensions: {package_dims['length']}x{package_dims['width']}x{package_dims['height']} inches")

        base_url = self._get_usps_api_base_url()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}"
        }

        if self._is_domestic_shipping(address):
            return self._get_domestic_rates(headers, base_url, address, weight_lbs, package_dims, origin_zip)
        else:
            return self._get_international_rates(headers, base_url, address, weight_lbs, package_dims, origin_zip)

    def _get_domestic_rates(self, headers, base_url, address, weight_lbs, package_dims, origin_zip):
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
                return self._parse_shipping_options(options)
            else:
                logger.warning(f"USPS domestic API returned {response.status_code}: {response.text}")
                return self._get_fallback_rates(headers, base_url, address, weight_lbs, package_dims, origin_zip)

        except Exception as e:
            logger.error(f"USPS domestic API error: {e}")
            return self._get_fallback_rates(headers, base_url, address, weight_lbs, package_dims, origin_zip)

    def _parse_shipping_options(self, options):
        """Parse shipping options from API response"""
        services = []

        for option in options:
            mail_class = option.get('mailClass')
            rate_options = option.get('rateOptions', [])

            if rate_options:
                price = rate_options[0].get('totalBasePrice', 0)
                base_service_name = mail_class.replace('_', ' ').title() if mail_class else 'Service'
                service_name = f"USPS {base_service_name}"

                services.append({
                    "service_type": mail_class,
                    "service_name": service_name,
                    "rate": Money(Decimal(str(price)), "USD")
                })
                logger.info(f"Found service: {service_name} ${price}")

        return services

    def _get_international_rates(self, headers, base_url, address, weight_lbs, package_dims, origin_zip):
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
            return self._parse_shipping_options(options)
            
        except Exception as e:
            logger.error(f"International API error: {e}")
            return []

    def _get_fallback_rates(self, headers, base_url, address, weight_lbs, package_dims, origin_zip):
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
                        base_service_name = mail_class.replace("_", " ").title()
                        return {
                            "service_type": mail_class,
                            "service_name": f"USPS {base_service_name}",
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
                    logger.info(f"Fallback found: {result['service_name']} ${result['rate'].amount}")

        return services

    def _get_shipper_from_warehouse(self, checkout_or_order) -> Optional[Dict[str, Any]]:
        """Extract shipper information from checkout/order warehouse data if available"""
        try:
            # Handle checkout object
            if hasattr(checkout_or_order, 'lines') and hasattr(checkout_or_order, 'token'):
                # This is a checkout
                lines = checkout_or_order.lines.all()
                for line in lines:
                    if hasattr(line, 'variant') and hasattr(line.variant, 'stocks'):
                        stocks = line.variant.stocks.all()
                        for stock in stocks:
                            if hasattr(stock, 'warehouse') and stock.warehouse:
                                warehouse = stock.warehouse
                                return self._format_warehouse_as_shipper(warehouse)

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

    def _create_usps_shipment(
        self,
        order,
        service_type: str,
        weight_lbs: float,
        package_dims: Dict[str, Any],
        label_format: str = "PDF",
    ) -> Dict[str, Any]:
        """Create USPS shipment and generate label"""
        token = self._get_usps_access_token()
        if not token:
            raise RuntimeError("USPS OAuth token unavailable")

        base_url = self._get_usps_api_base_url()

        # Determine if this is domestic or international shipping
        to = order.shipping_address
        is_domestic = to.country.code == 'US'

        # Get shipper from warehouse (required)
        shipper_from_warehouse = self._get_shipper_from_warehouse(order)
        if not shipper_from_warehouse:
            logger.error("No warehouse information found for USPS shipment - cannot create shipper configuration")
            raise RuntimeError("USPS shipping requires warehouse address information. Please ensure the order has proper warehouse allocation.")

        if is_domestic:
            url = f"{base_url}/labels/v3/label"
            return self._create_domestic_shipment(url, order, service_type, weight_lbs, package_dims, label_format, token, shipper_from_warehouse)
        else:
            url = f"{base_url}/international-labels/v3/international-label"
            return self._create_international_shipment(url, order, service_type, weight_lbs, package_dims, label_format, token, shipper_from_warehouse)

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
                "mailClass": service_type.upper(),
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
                "mailClass": service_type.upper(),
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

        # Calculate package details from order
        weight_lbs = 0
        for line in order.lines.all():
            variant = line.variant
            quantity = line.quantity
            variant_weight = variant.weight

            if variant_weight:
                if hasattr(variant_weight, 'value'):
                    weight_value = float(variant_weight.value)
                    if hasattr(variant_weight, 'unit') and 'g' in str(variant_weight.unit):
                        weight_value = weight_value / 1000
                else:
                    weight_value = float(variant_weight)

                line_weight_kg = quantity * weight_value
                weight_lbs += self._convert_kg_to_lbs(line_weight_kg)

        weight_lbs = max(weight_lbs, 0.1)  # Minimum weight

        # Calculate package dimensions (reuse existing logic)
        package_dims = self._calculate_package_dimensions_for_order(order)

        return self._create_usps_shipment(order, service_type, weight_lbs, package_dims, label_format)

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
            "weight_lbs": float(weight_lbs),
            "package_dims": package_dims,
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
        logger.info("USPSPlugin: get_shipping_methods_for_checkout called")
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
                
                line_weight = quantity * weight_value
                weight += line_weight
            else:
                logger.info(f"No weight found for variant {variant.id}")
        
        weight = max(weight, 0.1)  # Minimum weight
        logger.info(f"Total calculated weight: {weight} kg")
        
        available_services = self._get_usps_rates(address, weight, checkout)
        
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

        # Store snapshot for later shipment creation (reuse calculated values)
        if available_services:
            try:
                self._cache_rate_snapshot(
                    checkout=checkout,
                    weight_lbs=self._convert_kg_to_lbs(weight),
                    package_dims=self._calculate_package_dimensions(checkout),
                    rates=[
                        {"service_type": s["service_type"], "service_name": s["service_name"], "rate": s["rate"]}
                        for s in available_services
                    ],
                )
            except Exception as e:
                logger.error(f"Failed to cache USPS rate snapshot: {e}")

        return (previous_value or []) + usps_methods

    def order_fully_paid(self, order, previous_value, **kwargs):
        """
        Create USPS label once the order is fully paid. Only act if this plugin owns
        the selected shipping method and it's a USPS shipping method.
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

            # Check if snapshot exists before creating shipment
            snap = self._load_snapshot_from_order(order)
            if snap:
                logger.info(f"USPSPlugin: Found existing snapshot: {snap}")
            else:
                logger.info("USPSPlugin: No snapshot found, will create from order data")

            result = self.create_shipment(order, selected_method_id, label_format="PDF")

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

    def order_created(self, order, previous_value, **kwargs):
        """
        Copy the cached checkout snapshot into order.private_metadata if needed.
        """
        return previous_value
