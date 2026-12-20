"""Handlers that add, remove, inspect and configure map layers.

Layer *content* (features, fields, expressions) lives in ``features``; layer
*symbology* lives in ``style``.
"""

import fnmatch
import html
import math
import os
import re
import tempfile
import time
from typing import ClassVar
from urllib.parse import parse_qsl, unquote, urlsplit

from qgis.core import (
    QgsCoordinateTransform,
    QgsCsException,
    QgsFeatureRequest,
    QgsLayerTreeGroup,
    QgsLayerTreeLayer,
    QgsMapLayerStyle,
    QgsMessageLog,
    QgsProject,
    QgsRasterLayer,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsVectorLayerJoinInfo,
)
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtXml import QDomDocument

from ..compat import (
    DEFAULT_RASTER_STATS_SAMPLE_SIZE,
    LAYER_RASTER,
    LAYER_VECTOR,
    MSG_INFO,
    MSG_WARNING,
    RASTER_ALPHA_BAND,
    RASTER_STATS_BASIC,
    RENDER_UNIT_POINTS,
    WRITER_NO_ERROR,
    band_statistics,
)
from ..errors import CommandError
from ..limits import (
    LONG_LOOP_TIMEOUT,
    MAX_ERROR_LENGTH,
    MAX_FONT_SIZE,
    MAX_LAYER_LIMIT,
    MAX_LAYER_OFFSET,
    MAX_TRACKED_ERRORS,
    MIN_LAYER_LIMIT,
    validate_finite_float,
    validate_int_range,
)
from ..registry import command
from ..wire import zip_strict

_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")


def _to_bool(value):
    """Parse a boolean the MCP tool may send as a string.

    ``bool("false")`` is True, so the value has to be read, not truthiness-tested.
    """
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise CommandError(f"Not a boolean: {value!r}. Use true or false")


class LayerHandlers:
    """Adding, removing, inspecting and configuring map layers."""

    _LOCAL_VECTOR_PROVIDERS: ClassVar[frozenset] = frozenset(
        ("ogr", "delimitedtext", "memory", "gpx", "spatialite")
    )
    _LOCAL_RASTER_PROVIDERS: ClassVar[frozenset] = frozenset(("gdal",))
    _MAX_UNQUOTE_PASSES: ClassVar[int] = 5
    _AUTHCFG_RE: ClassVar[re.Pattern] = re.compile(r"(?:^|[^a-z0-9_])authcfg\s*=", re.IGNORECASE)
    _URI_SCHEME_RE: ClassVar[re.Pattern] = re.compile(
        r"(?:^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*)://", re.IGNORECASE
    )
    _REMOTE_VSI_RE: ClassVar[re.Pattern] = re.compile(
        r"/vsi(?:curl|s3|gs|az|adls|oss|swift|hdfs|webhdfs)(?:_streaming)?(?:/|\?|$)",
        re.IGNORECASE,
    )
    _REMOTE_DRIVER_PREFIX_RE: ClassVar[re.Pattern] = re.compile(
        r"^\s*(?:pg|postgresql|wfs|wms|wmts|wcs|ogcapi|oapif|xyz|oci|mysql|mssql|mssqlspatial|"
        r"odbc|mongodb|mongodbv3|dods|elastic|couchdb|cloudant|carto|cartodb|amigocloud|"
        r"plscenes|sosi|esrijson|eeda|ngw|stacit|stacta|http|https|ftp|ftps|sftp)\s*:",
        re.IGNORECASE,
    )

    @classmethod
    def _iter_unquoted(cls, value):
        """Yield *value* and up to ``_MAX_UNQUOTE_PASSES`` percent/entity-decoded forms."""
        current = value
        yield current
        for _ in range(cls._MAX_UNQUOTE_PASSES):
            decoded = html.unescape(unquote(current))
            if decoded == current:
                break
            current = decoded
            yield current

    @classmethod
    def _reject_authcfg(cls, value, label):
        """Reject raw or percent-encoded ``authcfg=`` provider parameters."""
        for candidate in cls._iter_unquoted(value):
            if cls._AUTHCFG_RE.search(candidate):
                raise CommandError(f"{label} must not inject authcfg provider parameters")

    @classmethod
    def _validate_local_provider(cls, provider, allowed, kind):
        """Validate and normalize *provider* against a local-provider allowlist."""
        if not isinstance(provider, str) or not provider.strip():
            raise CommandError(f"Invalid {kind} provider: {provider!r}")
        normalized = provider.strip().lower()
        if normalized not in allowed:
            allowed_list = ", ".join(sorted(allowed))
            raise CommandError(
                f"Provider {provider!r} is not allowed for {kind} layers "
                f"(allowed local providers: {allowed_list}). "
                "Use add_web_layer for web services or add_layer_from_connection for databases."
            )
        return normalized

    @classmethod
    def _validate_uri_schemes(cls, normalized):
        """Reject non-file URI schemes and remote file:// authorities or UNC paths."""
        for match in cls._URI_SCHEME_RE.finditer(normalized):
            scheme = match.group(1)
            if scheme.lower() != "file":
                raise CommandError(
                    f"Remote URI scheme '{scheme}://' is not allowed for local layers. "
                    "Use add_web_layer for web services or add_layer_from_connection for databases."
                )
            parsed = urlsplit(normalized[match.start(1) :])
            if (parsed.netloc and parsed.netloc.lower() != "localhost") or parsed.path.startswith(
                "//"
            ):
                raise CommandError(
                    "Remote file:// URIs are not allowed for local layers. "
                    "Use add_web_layer for web services or add_layer_from_connection for databases."
                )

    @classmethod
    def _validate_local_source(cls, path):
        """Validate that a local layer *path* does not inject authcfg, XML, UNC, or remote URIs."""
        if (
            not isinstance(path, str)
            or not path.strip()
            or any(c in path for c in ("\r", "\n", "\x00"))
        ):
            raise CommandError("Invalid layer path")
        cls._reject_authcfg(path, "Layer source")
        for candidate in cls._iter_unquoted(path):
            stripped = candidate.strip()
            if stripped.startswith("<"):
                raise CommandError(
                    "Inline XML layer definitions are not allowed for local layers. "
                    "Use add_web_layer for web services or add_layer_from_connection for databases."
                )
            normalized = stripped.replace("\\", "/")
            if normalized.startswith("//"):
                raise CommandError(
                    "UNC or network share paths are not allowed for local layers. "
                    "Use add_web_layer for web services or add_layer_from_connection for databases."
                )
            cls._validate_uri_schemes(normalized)
            if cls._REMOTE_VSI_RE.search(normalized) or cls._REMOTE_DRIVER_PREFIX_RE.match(
                stripped
            ):
                raise CommandError(
                    "Remote data sources are not allowed for local layers. "
                    "Use add_web_layer for web services or add_layer_from_connection for databases."
                )

    def _add_layer(self, path, name, provider, layer_class, kind):
        """Load *path* with *layer_class*, add it to the project and log it."""
        self._validate_local_source(path)
        layer = layer_class(path, name or os.path.basename(path), provider)
        if not layer.isValid():
            raise CommandError(f"Layer is not valid: {path}{self._load_error(layer)}")

        QgsProject.instance().addMapLayer(layer)
        QgsMessageLog.logMessage(f"{kind} layer added: {layer.name()}", self.LOG_TAG, MSG_INFO)
        return layer

    @staticmethod
    def _with_crs(layer, response):
        """Add the layer's CRS to *response*, warning when it has none.

        A file without a .prj loads valid with no CRS, and depending on the
        user's settings QGIS may then assume the project CRS - every later
        coordinate and measurement rests on that guess.
        """
        response["crs"] = layer.crs().authid()
        if layer.isSpatial() and not layer.crs().isValid():
            response["warning"] = (
                "The layer has no CRS (missing .prj or georeferencing); set one with "
                "set_layer_crs before trusting coordinates or measurements"
            )
        return response

    @command
    def add_vector_layer(self, path, name=None, provider="ogr", **kwargs):
        normalized_provider = self._validate_local_provider(
            provider, self._LOCAL_VECTOR_PROVIDERS, "vector"
        )
        layer = self._add_layer(path, name, normalized_provider, QgsVectorLayer, "Vector")
        return self._with_crs(
            layer,
            {
                "id": layer.id(),
                "name": layer.name(),
                "type": self._get_layer_type(layer),
                "feature_count": layer.featureCount(),
            },
        )

    @command
    def add_raster_layer(self, path, name=None, provider="gdal", **kwargs):
        normalized_provider = self._validate_local_provider(
            provider, self._LOCAL_RASTER_PROVIDERS, "raster"
        )
        layer = self._add_layer(path, name, normalized_provider, QgsRasterLayer, "Raster")
        return self._with_crs(
            layer,
            {
                "id": layer.id(),
                "name": layer.name(),
                "type": "raster",
                "width": layer.width(),
                "height": layer.height(),
            },
        )

    @command
    def get_layers(self, limit=50, offset=0, include_counts=True, ids_only=False, **kwargs):
        limit = validate_int_range(limit, "limit", MIN_LAYER_LIMIT, MAX_LAYER_LIMIT)
        offset = validate_int_range(offset, "offset", 0, MAX_LAYER_OFFSET)
        project = QgsProject.instance()
        all_layers = list(project.mapLayers().items())
        total_count = len(all_layers)
        page_end = offset + limit
        page = all_layers[offset:page_end]

        if ids_only:
            layers = [{"id": layer_id} for layer_id, _ in page]
            return {"layers": layers, "total_count": total_count, "offset": offset, "limit": limit}

        tree_map = self._layer_tree_map(project) if page else {}
        deadline = self._make_deadline("get_layers")
        deadline_expired = False
        counts_truncated = False
        layers = []
        for layer_id, layer in page:
            if not deadline_expired:
                try:
                    deadline.check()
                except CommandError:
                    if not include_counts:
                        raise
                    deadline_expired = True

            layer_info = {
                "id": layer_id,
                "name": layer.name(),
                "type": self._get_layer_type(layer),
                "visible": self._is_visible(project, layer_id, tree_map=tree_map),
            }

            if layer.type() == LAYER_VECTOR:
                layer_info["geometry_type"] = layer.geometryType()
                if include_counts:
                    if deadline_expired:
                        counts_truncated = True
                    else:
                        layer_info["feature_count"] = layer.featureCount()
            elif layer.type() == LAYER_RASTER:
                layer_info.update({"width": layer.width(), "height": layer.height()})

            layers.append(layer_info)

        result = {"layers": layers, "total_count": total_count, "offset": offset, "limit": limit}
        if counts_truncated:
            result["counts_truncated"] = True
        return result

    @command
    def remove_layer(self, layer_id, **kwargs):
        layer_name = self._layer(layer_id).name()
        QgsProject.instance().removeMapLayer(layer_id)
        QgsMessageLog.logMessage(f"Layer removed: {layer_name}", self.LOG_TAG, MSG_INFO)
        return {"ok": True}

    @command
    def zoom_to_layer(self, layer_id, **kwargs):
        self.iface.setActiveLayer(self._layer(layer_id))
        self.iface.zoomToActiveLayer()
        return {"ok": True}

    @command
    def set_layer_visibility(self, layer_id, visible, **kwargs):
        self._layer(layer_id)  # existence check, standard "not found" message
        tree_layer = QgsProject.instance().layerTreeRoot().findLayer(layer_id)
        if tree_layer is None:
            raise CommandError(f"Layer not found in layer tree: {layer_id}")

        tree_layer.setItemVisibilityChecked(visible)
        # Phase 1B: Stripped layer_id, return only visible state
        return {"visible": visible}

    @command
    def get_raster_info(self, layer_id, exact_stats=False, **kwargs):
        layer = self._get_raster_layer(layer_id)

        dp = layer.dataProvider()
        extent = layer.extent()
        exact = bool(exact_stats)
        sample_size = 0 if exact else DEFAULT_RASTER_STATS_SAMPLE_SIZE

        # Phase 1B: Stripped layer_id, name
        info = {
            "width": layer.width(),
            "height": layer.height(),
            "band_count": layer.bandCount(),
            "crs": layer.crs().authid(),
            "extent": self._extent_dict(extent),
            "stats_approximate": not exact,
            "bands": [],
        }

        for band in range(1, layer.bandCount() + 1):
            band_info = {"band": band}
            try:
                stats = band_statistics(dp, band, stats=RASTER_STATS_BASIC, sample_size=sample_size)
                band_info.update(
                    {
                        "min": stats.minimumValue,
                        "max": stats.maximumValue,
                        "mean": stats.mean,
                        "stdev": stats.stdDev,
                    }
                )
            except Exception as e:
                QgsMessageLog.logMessage(
                    f"Could not compute stats for band {band}: {e}", self.LOG_TAG, MSG_WARNING
                )
            # The source nodata value only excludes pixels from the statistics
            # when QGIS is set to use it; reporting it unconditionally implied
            # nodata pixels were excluded when they were counted as data.
            if dp.sourceHasNoDataValue(band):
                band_info["nodata"] = dp.sourceNoDataValue(band)
                band_info["nodata_used"] = bool(dp.useSourceNoDataValue(band))
            user_ranges = [[r.min(), r.max()] for r in dp.userNoDataValues(band)]
            if user_ranges:
                band_info["user_nodata"] = user_ranges
            scale, offset = dp.bandScale(band), dp.bandOffset(band)
            if (scale, offset) != (1.0, 0.0):
                # Statistics come back scaled; the nodata value is the raw one.
                band_info.update({"scale": scale, "offset": offset})
                band_info["note"] = "min/max/mean/stdev are scaled; nodata is the raw stored value"
            info["bands"].append(band_info)

        return info

    @command
    def get_layer_info(self, layer_id, **kwargs):
        layer = self._layer(layer_id)
        extent = layer.extent()

        info = {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "crs": layer.crs().authid(),
            "extent": self._extent_dict(extent),
            "source": self._redact_uri(layer.source()),
            "provider": layer.providerType(),
            "is_valid": layer.isValid(),
        }

        if layer.type() == LAYER_VECTOR:
            info["feature_count"] = layer.featureCount()
            info["geometry_type"] = layer.geometryType()
            info["fields"] = [
                {"name": f.name(), "type": f.typeName(), "length": f.length()}
                for f in layer.fields()
            ]
        elif layer.type() == LAYER_RASTER:
            info["width"] = layer.width()
            info["height"] = layer.height()
            info["band_count"] = layer.bandCount()

        return info

    @command
    def get_layer_schema(self, layer_id, **kwargs):
        layer = self._get_vector_layer(layer_id)

        # Phase 1B: Stripped layer_id, layer_name
        return {
            "geometry_type": layer.geometryType(),
            "crs": layer.crs().authid(),
            "fields": [
                {
                    "name": f.name(),
                    "type": f.typeName(),
                    "length": f.length(),
                    "precision": f.precision(),
                    "is_numeric": f.isNumeric(),
                }
                for f in layer.fields()
            ],
        }

    @command
    def find_layer(self, name_pattern, **kwargs):
        self._require_str(name_pattern, "name_pattern")
        project = QgsProject.instance()
        matches = []
        pattern_lower = name_pattern.lower()
        for layer_id, layer in project.mapLayers().items():
            name_lower = layer.name().lower()
            if fnmatch.fnmatch(name_lower, pattern_lower) or pattern_lower in name_lower:
                matches.append(
                    {
                        "id": layer_id,
                        "name": layer.name(),
                        "type": self._get_layer_type(layer),
                    }
                )
        return {"layers": matches, "count": len(matches)}

    @command
    def create_memory_layer(self, name, geometry_type, crs="EPSG:4326", fields=None, **kwargs):
        self._require_str(name, "name")
        self._require_str(geometry_type, "geometry_type")
        self._parse_crs(crs)
        field_parts = []
        if fields is not None:
            if not isinstance(fields, list):
                raise CommandError(f"fields must be a list, got {type(fields).__name__}")
            for i, f in enumerate(fields):
                if not isinstance(f, dict):
                    raise CommandError(f"Field {i} must be an object, got {type(f).__name__}")
                if "name" not in f or "type" not in f:
                    raise CommandError(f"Field {i} must include 'name' and 'type'")
                self._require_str(f["name"], f"Field {i} 'name'")
                self._require_str(f["type"], f"Field {i} 'type'")
                field_parts.append(f"field={f['name']}:{f['type']}")

        uri = f"{geometry_type}?crs={crs}"
        if field_parts:
            uri += "&" + "&".join(field_parts)

        layer = QgsVectorLayer(uri, name, "memory")
        if not layer.isValid():
            raise CommandError(f"Failed to create memory layer: {uri}")

        QgsProject.instance().addMapLayer(layer)
        return {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "feature_count": 0,
        }

    @command
    def duplicate_layer(self, layer_id, new_name=None, **kwargs):
        """Duplicate a layer (with its style) under a new name."""
        project = QgsProject.instance()
        layer = self._layer(layer_id)
        clone = layer.clone()
        clone.setName(new_name or f"{layer.name()} copy")
        project.addMapLayer(clone)
        return {"ok": True, "output_layer_id": clone.id(), "name": clone.name()}

    @command
    def set_layer_order(self, layer_ids, **kwargs):
        """Reorder layer tree nodes (top to bottom); tree order is draw order.

        Listed layers are rearranged into the given order within their common
        parent; unlisted siblings keep their slots. Deliberately does NOT use
        QGIS's custom draw order - that freezes a snapshot list, so any layer
        added afterwards would silently draw behind everything; any existing
        custom order is cleared for the same reason.
        """
        if not isinstance(layer_ids, list) or not layer_ids:
            raise CommandError("layer_ids must be a non-empty list")
        if any(not isinstance(lid, str) or not lid for lid in layer_ids):
            raise CommandError("layer_ids must contain non-empty strings")
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        layer_ids = list(dict.fromkeys(layer_ids))  # a repeated id would insert its node twice
        tree_map = self._layer_tree_map(project)
        nodes = []
        for lid in layer_ids:
            node = tree_map.get(lid)
            if node is None:
                raise CommandError(f"Layer not found in layer tree: {lid}")
            nodes.append(node)
        parent = nodes[0].parent()
        for node in nodes[1:]:
            if node.parent() is not parent:
                raise CommandError("All layers must be in the same group to reorder")

        siblings = list(parent.children())
        slots = sorted(siblings.index(n) for n in nodes)
        new_order = list(siblings)
        for slot, node in zip_strict(slots, nodes):
            new_order[slot] = node
        clones = [n.clone() for n in new_order]
        parent.insertChildNodes(0, clones)
        for node in siblings:
            parent.removeChildNode(node)

        root.setHasCustomLayerOrder(False)
        return {"ok": True, "order": layer_ids}

    def _layer_tree_node(self, node):
        """Recursively build a dict for a layer tree node."""
        if isinstance(node, QgsLayerTreeGroup):
            children = [self._layer_tree_node(c) for c in node.children()]
            result = {
                "type": "group",
                "name": node.name(),
                "visible": node.isVisible(),
                "children": children,
            }
            return result
        elif isinstance(node, QgsLayerTreeLayer):
            layer = node.layer()
            result = {
                "type": "layer",
                "name": node.name(),
                "visible": node.isVisible(),
            }
            if layer:
                result["layer_id"] = layer.id()
                result["layer_type"] = self._get_layer_type(layer)
            return result
        return {"type": "unknown", "name": str(node)}

    @command
    def get_layer_tree(self, **kwargs):
        root = QgsProject.instance().layerTreeRoot()
        children = [self._layer_tree_node(c) for c in root.children()]
        return {"children": children}

    @staticmethod
    def _group(root, name, label):
        """The one group named *name* anywhere under *root*, or raise.

        findGroup() returns the first match, so with two groups of one name
        the layer silently went into whichever the tree listed first.
        """

        def named(node):
            for child in node.children():
                if isinstance(child, QgsLayerTreeGroup):
                    if child.name() == name:
                        yield child
                    yield from named(child)

        matches = list(named(root))
        if not matches:
            raise CommandError(f"{label} not found: {name}")
        if len(matches) > 1:
            raise CommandError(
                f"{len(matches)} groups are named '{name}'; rename one so it can be told apart"
            )
        return matches[0]

    @command
    def create_layer_group(self, name, parent=None, **kwargs):
        root = QgsProject.instance().layerTreeRoot()
        target = self._group(root, parent, "Parent group") if parent else root
        target.addGroup(name)
        return {"name": name, "ok": True}

    @command
    def move_layer_to_group(self, layer_id, group_name, **kwargs):
        project = QgsProject.instance()
        root = project.layerTreeRoot()

        node = root.findLayer(layer_id)
        if node is None:
            raise CommandError(f"Layer not found in tree: {layer_id}")

        target = self._group(root, group_name, "Group")

        clone = node.clone()
        target.addChildNode(clone)
        node.parent().removeChildNode(node)
        return {"ok": True}

    @staticmethod
    def _validate_opacity(value):
        return validate_finite_float(value, "opacity", min_value=0.0, max_value=1.0)

    @staticmethod
    def _validate_min_scale(value):
        return validate_finite_float(value, "min_scale", min_value=0.0)

    @staticmethod
    def _validate_max_scale(value):
        return validate_finite_float(value, "max_scale", min_value=0.0)

    # property name -> (coercion, QgsMapLayer setter). The setter is named
    # rather than bound because the layer only exists per call; the "Supported:"
    # list in the error is now generated from the table, so it cannot go stale.
    _LAYER_PROPERTIES: ClassVar[dict] = {
        "opacity": (_validate_opacity.__func__, "setOpacity"),
        "name": (str, "setName"),
        "scale_visibility": (_to_bool, "setScaleBasedVisibility"),
        "min_scale": (_validate_min_scale.__func__, "setMinimumScale"),
        "max_scale": (_validate_max_scale.__func__, "setMaximumScale"),
    }

    @command
    def set_layer_property(self, layer_id, property, value, **kwargs):
        layer = self._layer(layer_id)
        coerce, setter = self._pick(self._LAYER_PROPERTIES, property, "property")
        try:
            applied = coerce(value)
        except (TypeError, ValueError) as e:
            raise CommandError(f"Invalid value {value!r} for property '{property}': {e}") from e
        canvas = self._canvas()
        getattr(layer, setter)(applied)

        canvas.refresh()
        # The coerced value, so the caller sees what was set, not what was sent.
        return {"ok": True, "property": property, "value": applied}

    @command
    def get_layer_extent(self, layer_id, **kwargs):
        layer = self._layer(layer_id)
        extent = layer.extent()
        # A layer with no features has a null extent whose bounds are NaN;
        # report it explicitly instead of leaking NaN to the client. Test the
        # bounds themselves - QgsRectangle.isEmpty() is also true for the
        # zero-area extent of a single-point layer, which is a real extent.
        bounds = (extent.xMinimum(), extent.yMinimum(), extent.xMaximum(), extent.yMaximum())
        if extent.isNull() or not all(math.isfinite(b) for b in bounds):
            return {
                "xmin": None,
                "ymin": None,
                "xmax": None,
                "ymax": None,
                "crs": layer.crs().authid(),
                "empty": True,
            }
        return {
            **self._extent_dict(extent),
            "crs": layer.crs().authid(),
        }

    @command
    def get_active_layer(self, **kwargs):
        """Get the currently active (selected) layer in the layer panel."""
        layer = self.iface.activeLayer()
        if not layer:
            return {"active": False, "layer_id": None, "name": None, "type": None}
        return {
            "active": True,
            "layer_id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
        }

    @command
    def set_active_layer(self, layer_id, **kwargs):
        """Set the active layer by ID."""
        layer = self._layer(layer_id)
        self.iface.setActiveLayer(layer)
        return {"ok": True, "layer_id": layer_id, "name": layer.name()}

    @command
    def get_layer_labeling(self, layer_id, **kwargs):
        """Get labeling configuration for a vector layer."""
        layer = self._get_vector_layer(layer_id)
        result = {
            "layer_id": layer_id,
            "enabled": layer.labelsEnabled(),
        }
        labeling = layer.labeling()
        if labeling:
            settings = labeling.settings()
            result["field_name"] = settings.fieldName
            result["is_expression"] = settings.isExpression
            result["font_size"] = settings.format().size()
            result["color"] = settings.format().color().name()
            result["placement"] = str(settings.placement)
        return result

    @command
    def set_layer_labeling(
        self, layer_id, enabled=True, field_name=None, font_size=None, color=None, **kwargs
    ):
        """Configure labeling for a vector layer."""
        from qgis.core import QgsPalLayerSettings, QgsTextFormat, QgsVectorLayerSimpleLabeling

        layer = self._get_vector_layer(layer_id)

        if not enabled:
            layer.setLabelsEnabled(False)
            layer.triggerRepaint()
            return {"ok": True, "layer_id": layer_id, "enabled": False}

        settings = QgsPalLayerSettings()
        if field_name:
            settings.fieldName = field_name
            settings.isExpression = False

        text_format = QgsTextFormat()
        if font_size is not None:
            parsed_font_size = self._parse_finite_float(
                font_size,
                "font_size",
                min_value=0.0,
                max_value=MAX_FONT_SIZE,
                strict_min=True,
            )
            text_format.setSize(parsed_font_size)
            text_format.setSizeUnit(RENDER_UNIT_POINTS)
        if color:
            text_format.setColor(QColor(color))
        settings.setFormat(text_format)

        labeling = QgsVectorLayerSimpleLabeling(settings)
        layer.setLabeling(labeling)
        layer.setLabelsEnabled(True)
        layer.triggerRepaint()
        return {"ok": True, "layer_id": layer_id, "enabled": True, "field_name": field_name}

    @command
    def get_layer_crs(self, layer_id, **kwargs):
        """Get the CRS of a layer."""
        layer = self._layer(layer_id)
        crs = layer.crs()
        return {
            "layer_id": layer_id,
            "authid": crs.authid(),
            "description": crs.description(),
            "is_geographic": crs.isGeographic(),
            # toProj4() is deprecated in QGIS 4 (toProj() since 3.10); keep the
            # key name, which is what callers read.
            "proj4": crs.toProj() if hasattr(crs, "toProj") else crs.toProj4(),
        }

    @command
    def set_layer_crs(self, layer_id, crs, **kwargs):
        """Set the CRS of a layer."""
        layer = self._layer(layer_id)
        new_crs = self._parse_crs(crs)
        layer.setCrs(new_crs)
        return {"ok": True, "layer_id": layer_id, "crs": new_crs.authid()}

    # service -> (layer class, provider key, default name, uri prefix). The
    # prefix is concatenated rather than str.format()ed: a URL may legitimately
    # contain braces, which format() would try to interpret.
    _WEB_SERVICES: ClassVar[dict] = {
        "xyz": (QgsRasterLayer, "wms", "XYZ Layer", "type=xyz&url="),
        "wms": (QgsRasterLayer, "wms", "WMS Layer", ""),
        "wfs": (QgsVectorLayer, "WFS", "WFS Layer", ""),
    }

    # How a service takes a CRS in its provider uri. A service missing from this
    # table has no say in it: XYZ is a Web Mercator tile scheme and the wms
    # provider ignores `crs=` for `type=xyz` (verified on QGIS 4.0 - the layer
    # comes back EPSG:3857 whatever you ask for), which is exactly why this
    # parameter used to be accepted and then silently dropped.
    _WEB_CRS_URI: ClassVar[dict] = {
        "wms": "crs={crs}&",
        "wfs": "srsname='{crs}' ",
    }
    _WEB_FIXED_CRS = "EPSG:3857"
    _WEB_TYPE_XYZ_RE: ClassVar[re.Pattern] = re.compile(
        r"(?:^|[&\s])type\s*=\s*['\"]?xyz\b", re.IGNORECASE
    )
    _WEB_URL_PARAM_RE: ClassVar[re.Pattern] = re.compile(
        r"(?:^|[&\s])url\s*=\s*('[^']*'|\"[^\"]*\"|[^\s&]+)", re.IGNORECASE
    )

    @classmethod
    def _add_url_target(cls, targets, seen, raw_value):
        cleaned = raw_value.strip().strip("'\"")
        if cleaned not in seen:
            seen.add(cleaned)
            targets.append(cleaned)
        for decoded in cls._iter_unquoted(cleaned):
            if decoded not in seen and cls._URI_SCHEME_RE.search(decoded):
                seen.add(decoded)
                targets.append(decoded)

    @classmethod
    def _inspect_wms_pairs(cls, candidate, targets, seen):
        for raw_key, raw_val in parse_qsl(candidate, keep_blank_values=True):
            decoded_keys = {k.strip().lower() for k in cls._iter_unquoted(raw_key)}
            if "type" in decoded_keys and any(
                v.strip().strip("'\"").lower() == "xyz" for v in cls._iter_unquoted(raw_val)
            ):
                raise CommandError("Use service='xyz' for XYZ tile layers")
            if "url" in decoded_keys:
                cls._add_url_target(targets, seen, raw_val)

    @classmethod
    def _extract_web_url_targets(cls, service, url):
        targets = []
        seen = set()
        for candidate in cls._iter_unquoted(url):
            if service == "wms":
                if cls._WEB_TYPE_XYZ_RE.search(candidate):
                    raise CommandError("Use service='xyz' for XYZ tile layers")
                cls._inspect_wms_pairs(candidate, targets, seen)
            for match in cls._WEB_URL_PARAM_RE.findall(candidate):
                cls._add_url_target(targets, seen, match)
        return targets

    @classmethod
    def _validate_web_source(cls, service, url):
        if (
            not isinstance(url, str)
            or not url.strip()
            or any(c in url for c in ("\r", "\n", "\x00"))
        ):
            raise CommandError("Invalid web layer URL")
        cls._reject_authcfg(url, "Web layer URL")
        if service == "xyz":
            cls._validate_http_url(url)
            if "&" in url:
                raise CommandError(
                    "XYZ tile URL must not contain raw '&' (URL-encode query parameters as %26)"
                )
            return

        targets = cls._extract_web_url_targets(service, url)
        if not targets:
            cls._validate_http_url(url)
            return

        distinct_hosts = set()
        for target in targets:
            hostname, port, _ = cls._parse_http_url(target)
            distinct_hosts.add((hostname.lower(), port))
            if len(distinct_hosts) > cls._DNS_MAX_DISTINCT_HOSTS:
                raise CommandError(
                    f"Web layer URL contains too many distinct hosts "
                    f"(maximum {cls._DNS_MAX_DISTINCT_HOSTS})"
                )

        deadline = time.monotonic() + cls._DNS_TOTAL_BUDGET
        resolved_hosts = set()
        for target in targets:
            cls._validate_http_url(target, deadline=deadline, resolved_hosts=resolved_hosts)

    def _web_layer_uri(self, service, url, crs, prefix):
        """Build the provider uri, applying *crs* where the service accepts one."""
        self._validate_web_source(service, url)
        uri = prefix + url
        if not crs:
            return uri
        self._parse_crs(crs)
        template = self._WEB_CRS_URI.get(service)
        if template is None:
            # Refuse rather than hand back a layer that is not in the requested
            # CRS: silently ignoring the argument is the bug being fixed here.
            if crs.upper() != self._WEB_FIXED_CRS:
                raise CommandError(
                    f"{service} tile layers are always {self._WEB_FIXED_CRS} (Web Mercator "
                    f"tile scheme), so crs={crs!r} cannot be honoured. Omit crs, or reproject "
                    "the map instead by setting the project CRS."
                )
            return uri
        if f"{template.split('=')[0]}=" in url:
            return uri  # the caller's own uri already specifies it
        return template.format(crs=crs) + uri

    @command
    def add_web_layer(self, url, service, name=None, crs=None, **kwargs):
        """Add a web layer (XYZ, WMS, WFS) to the project.

        *crs* defaults to unset, and only a CRS the caller actually asks for is
        written into the uri. Injecting one by default would override whatever a
        WMS serves natively - which is why the old ``EPSG:3857`` default could
        not have been applied even in principle.
        """
        self._require_str(service, "service")
        service = service.lower()
        layer_class, provider, default_name, prefix = self._pick(
            self._WEB_SERVICES, service, "web service"
        )
        uri = self._web_layer_uri(service, url, crs, prefix)
        layer = layer_class(uri, name or default_name, provider)

        if not layer.isValid():
            raise CommandError(f"Layer is not valid: {url}{self._load_error(layer)}")

        QgsProject.instance().addMapLayer(layer)
        # Report the CRS the layer actually got, so a caller can see what the
        # service agreed to rather than assuming the requested value stuck.
        return {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "crs": layer.crs().authid(),
        }

    @command
    def add_table_join(
        self, target_layer_id, join_layer_id, target_field, join_field, prefix="", **kwargs
    ):
        """Add a table join to a vector layer."""
        target_layer = self._get_vector_layer(target_layer_id)
        join_layer = self._get_vector_layer(join_layer_id)
        # addJoin accepts field names neither layer has, and every joined
        # column then reads NULL.
        for lyr, field in ((target_layer, target_field), (join_layer, join_field)):
            if lyr.fields().indexOf(field) < 0:
                raise CommandError(f"Field not found on {lyr.name()}: {field}")

        join_info = QgsVectorLayerJoinInfo()
        join_info.setTargetFieldName(target_field)
        join_info.setJoinLayerId(join_layer.id())
        join_info.setJoinFieldName(join_field)
        join_info.setUsingMemoryCache(True)
        if prefix:
            join_info.setPrefix(prefix)

        if target_layer.addJoin(join_info):
            return {"ok": True}
        else:
            raise CommandError("Failed to add table join")

    @staticmethod
    def _parse_qml_renderer(layer, text):
        """Parse QML XML, check root/renderer type against *layer*, return declared renderer."""
        doc = QDomDocument()
        ok, error, line, column = doc.setContent(text)
        if not ok:
            raise CommandError(
                f"QML is not well-formed XML: {error} (line {line}, column {column})"
            )
        root = doc.documentElement()
        if root.tagName() != "qgis":
            raise CommandError(f"QML root element must be <qgis>, got <{root.tagName()}>")

        vector = root.firstChildElement("renderer-v2")
        raster = root.firstChildElement("pipe").firstChildElement("rasterrenderer")
        own, other = (raster, vector) if layer.type() == LAYER_RASTER else (vector, raster)
        if own.isNull() and not other.isNull():
            kind = "vector" if own is raster else "raster"
            raise CommandError(f"QML holds a {kind} style; layer {layer.name()} is not {kind}")
        return None if own.isNull() else own.attribute("type") or None

    @command
    def apply_style_qml(self, layer_id, path=None, qml=None, **kwargs):
        """Apply a QML style (file ``path`` or inline ``qml`` text) to a layer.

        loadNamedStyle reports success on a file it only half understood, so the
        renderer the QML declares is compared with the one the layer ends up
        with; on any failure the previous style is put back.
        """
        if (path is None) == (qml is None):
            raise CommandError("Pass exactly one of 'path' or 'qml'")
        if path is not None:
            self._validate_local_file_path(path, label="Style path")
        layer = self._layer(layer_id)

        if path is not None:
            # Bytes, so the parser honours the file's own encoding declaration.
            try:
                with open(path, "rb") as f:
                    text = f.read()
            except OSError as e:
                raise CommandError(f"Cannot read style file {path}: {e}") from e
        else:
            text = qml
        declared = self._parse_qml_renderer(layer, text)

        previous = QgsMapLayerStyle()
        previous.readFromLayer(layer)
        if path is not None:
            message, success = layer.loadNamedStyle(path)
        else:
            fd, tmp = tempfile.mkstemp(suffix=".qml")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(qml)
                message, success = layer.loadNamedStyle(tmp)
            finally:
                os.remove(tmp)

        # Mesh and annotation layers have no renderer() at all.
        renderer = layer.renderer() if hasattr(layer, "renderer") else None
        loaded = renderer.type() if renderer is not None else None
        if not success or (declared and loaded != declared):
            previous.writeToLayer(layer)
            if success:
                message = f"QML declares renderer '{declared}' but QGIS loaded '{loaded}'"
            raise CommandError(f"Failed to apply style, previous style restored: {message}")

        self._refresh_layer_symbology(layer)
        return {"ok": True, "renderer": loaded, "message": message}

    @command
    def save_style_qml(self, layer_id, path, **kwargs):
        """Save a layer's style to a QML file."""
        self._validate_local_file_path(path, label="Style path")
        layer = self._layer(layer_id)

        message, success = layer.saveNamedStyle(path)
        if success:
            return {"ok": True, "path": path}
        else:
            raise CommandError(f"Failed to save style: {message}")

    _EXPORT_DEADLINE_INTERVAL: ClassVar[int] = 256

    def _stream_filtered_reprojected_export(
        self, layer, output_path, target_crs, filter_expression
    ):
        """Stream filtered features through QgsCoordinateTransform directly to disk."""
        dst_crs = self._parse_crs(target_crs, "target_crs")
        ext = os.path.splitext(output_path)[1].lstrip(".")
        driver = QgsVectorFileWriter.driverForExtension(ext) if ext else ""
        if not driver:
            raise CommandError(f"Unsupported output file extension for {output_path}")

        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = driver
        options.fileEncoding = "UTF-8"

        project = QgsProject.instance()
        writer = QgsVectorFileWriter.create(
            output_path,
            layer.fields(),
            layer.wkbType(),
            dst_crs,
            project.transformContext(),
            options,
        )
        warnings = []
        warning_count = 0
        try:
            if writer is None or writer.hasError() != WRITER_NO_ERROR:
                err = writer.errorMessage() if writer is not None else "unknown error"
                raise CommandError(f"Failed to create export writer for {output_path}: {err}")

            transform = QgsCoordinateTransform(layer.crs(), dst_crs, project)
            request = QgsFeatureRequest().setFilterExpression(filter_expression)
            timeout = getattr(self, "_PROCESSING_TIMEOUT", LONG_LOOP_TIMEOUT)
            deadline = self._make_deadline("export_layer", timeout=timeout)

            for idx, feature in enumerate(layer.getFeatures(request)):
                if idx % self._EXPORT_DEADLINE_INTERVAL == 0:
                    deadline.check()
                geom = feature.geometry() if feature.hasGeometry() else None
                if geom is not None and not geom.isNull():
                    try:
                        geom.transform(transform)
                    except QgsCsException as exc:
                        warning_count += 1
                        if len(warnings) < MAX_TRACKED_ERRORS:
                            warnings.append(
                                f"Feature {feature.id()} reprojection failed: {exc}"[
                                    :MAX_ERROR_LENGTH
                                ]
                            )
                        continue
                    feature.setGeometry(geom)
                if writer.addFeature(feature) is False:
                    raise CommandError(
                        f"Failed to write feature {feature.id()} to {output_path}: "
                        f"{writer.errorMessage()}"
                    )
        finally:
            del writer

        result = {"ok": True, "output": output_path}
        if warning_count:
            result["warnings"] = warnings
            result["warning_count"] = warning_count
        return result

    def _export_vector_layer(self, layer, output_path, target_crs, filter_expression):
        if filter_expression:
            self._check_filter_expression(layer, filter_expression)
            if target_crs:
                return self._stream_filtered_reprojected_export(
                    layer, output_path, target_crs, filter_expression
                )
            _, warnings = self._run_alg_with_warnings(
                "native:extractbyexpression",
                {"INPUT": layer, "EXPRESSION": filter_expression, "OUTPUT": output_path},
            )
            return {"ok": True, "output": output_path, **warnings}
        if target_crs:
            _, saved = self._run_alg_with_warnings(
                "native:reprojectlayer",
                {"INPUT": layer, "TARGET_CRS": target_crs, "OUTPUT": output_path},
            )
        else:
            _, saved = self._run_alg_with_warnings(
                "native:savefeatures", {"INPUT": layer, "OUTPUT": output_path}
            )
        return {"ok": True, "output": output_path, **saved}

    def _export_raster_layer(self, layer, output_path, target_crs, filter_expression):
        if filter_expression:
            # Ignoring it would hand back the whole raster as if filtered.
            raise CommandError("filter_expression applies to vector layers only")
        if not target_crs:
            self._run_alg("gdal:translate", {"INPUT": layer, "OUTPUT": output_path})
            return {"ok": True, "output": output_path}
        params = {"INPUT": layer, "TARGET_CRS": target_crs, "OUTPUT": output_path}
        dp = layer.dataProvider()
        # gdalwarp carries a source nodata over to the fill; without one it
        # fills the cells outside the reprojected footprint with 0, which
        # reads as real data. An alpha band marks them instead; gdalwarp
        # carries a source alpha band over by itself, but only the last one.
        bands = range(1, layer.bandCount() + 1)
        alpha = dp.colorInterpretation(layer.bandCount()) != RASTER_ALPHA_BAND and not all(
            dp.sourceHasNoDataValue(band) for band in bands
        )
        if alpha:
            params["EXTRA"] = "-dstalpha"
        self._run_alg("gdal:warpreproject", params)
        result = {"ok": True, "output": output_path}
        if alpha:
            result["alpha_band_added"] = True
            result["note"] = (
                "The source has no nodata value, so an alpha band (the last band) marks "
                "the cells outside the reprojected footprint; they would otherwise read as 0."
            )
        return result

    @command
    def export_layer(
        self, layer_id, output_path, target_crs=None, filter_expression=None, **kwargs
    ):
        """Export a vector/raster layer to disk. target_crs reprojects; format by extension."""
        self._validate_local_output_path(output_path, label="Export output path")
        layer = self._layer(layer_id)
        if layer.type() == LAYER_VECTOR:
            return self._export_vector_layer(layer, output_path, target_crs, filter_expression)
        if layer.type() == LAYER_RASTER:
            return self._export_raster_layer(layer, output_path, target_crs, filter_expression)
        raise CommandError(f"Unsupported layer type for export: {layer_id}")
