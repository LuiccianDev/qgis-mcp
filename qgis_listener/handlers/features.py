"""Handlers for feature and attribute content of vector layers.

Includes the edit-session commands. While a session is open the feature writes
go through the layer's edit buffer (undoable, discarded by rollback); with no
session they go straight to the data provider. Each write reports which path it
took via ``buffered``.
"""

import contextlib
import math
import re

from qgis.core import (
    QgsCoordinateTransform,
    QgsCsException,
    QgsExpression,
    QgsExpressionContext,
    QgsExpressionContextUtils,
    QgsExpressionNodeFunction,
    QgsFeature,
    QgsFeatureRequest,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
    QgsUnitTypes,
    QgsVectorLayer,
    QgsWkbTypes,
)

from ..compat import (
    FEAT_REQ_NO_GEOMETRY,
    FEATURE_REQ_NO_GEOMETRY,
    FIELD_TYPE_NAMES,
    GEOM_LINE,
    GEOM_POLYGON,
    GEOM_UNKNOWN,
    LAYER_VECTOR,
    REQ_EXACT_INTERSECT,
    REQ_NO_GEOMETRY,
    WKB_NO_GEOMETRY,
    make_field,
)
from ..errors import CommandError
from ..limits import (
    LONG_LOOP_TIMEOUT,
    MAX_FEATURE_BATCH,
    MAX_FEATURE_LIMIT,
    MAX_FEATURE_OFFSET,
    MAX_IDENTIFY_LIMIT,
    MAX_SELECTION_FIDS,
    MAX_SQL_ROWS,
    MAX_UNDO_STEPS,
    MAX_UNIQUE_VALUES,
    MIN_UNDO_STEPS,
    resolve_row_limit,
    validate_int_range,
    validate_list_length,
    validate_non_negative_finite,
)
from ..registry import command

# Child accessors of each QgsExpressionNode kind; PyQGIS has no findNodes().
_SINGLE_CHILDREN = (
    "opLeft",
    "opRight",
    "operand",
    "node",
    "lowerBound",
    "higherBound",
    "container",
    "index",
    "elseExp",
)


def _function_calls(node):
    """Every function node in the expression tree under *node*."""
    if isinstance(node, QgsExpressionNodeFunction):
        yield node
    kids = [getattr(node, name)() for name in _SINGLE_CHILDREN if hasattr(node, name)]
    for name in ("args", "list"):
        node_list = getattr(node, name)() if hasattr(node, name) else None
        if node_list is not None:
            kids.extend(node_list.list())
    for when_then in node.conditions() if hasattr(node, "conditions") else ():
        kids.extend((when_then.whenExp(), when_then.thenExp()))
    for kid in kids:
        if kid is not None:
            yield from _function_calls(kid)


def _measures_geometry(expression):
    """Whether *expression* calls area(), perimeter() or length() on a geometry.

    length() is also the string length: length("name") counts characters, so
    it only counts when its argument involves a geometry.
    """
    # The expression owns its node tree: keep it alive for the walk, or the
    # nodes are freed under it (a native crash on QGIS 4).
    parsed = QgsExpression(expression)
    root = parsed.rootNode()
    if root is None:
        return False
    functions = QgsExpression.Functions()
    for call in _function_calls(root):
        name = functions[call.fnIndex()].name()
        if name in ("area", "perimeter"):
            return True
        if name == "length":
            args = call.args().list() if call.args() is not None else []
            if args and args[0].needsGeometry():
                return True
    return False


_FIELD_TYPE_MAP = {name: name for name in FIELD_TYPE_NAMES}


class FeatureHandlers:
    """Feature and attribute content of vector layers, including edit sessions."""

    @staticmethod
    def _serialize_feature_geometry(geom, precision):
        """Convert a feature's geometry to a compact summary or WKT dict."""
        geom_type = geom.type()
        wkb_type_name = QgsWkbTypes.displayString(geom.wkbType())
        if geom_type in [GEOM_POLYGON, GEOM_LINE]:
            # The real vertex count: simplify(0.001) was in layer units,
            # ~100 m in degrees and 1 mm in metres, so not comparable.
            abstract = geom.constGet()
            points_count = abstract.nCoordinates() if abstract is not None else 0
            return {
                "type": geom_type,
                "wkb_type": wkb_type_name,
                "wkt_summary": f"{wkb_type_name} with {points_count} points",
                "bbox": [
                    geom.boundingBox().xMinimum(),
                    geom.boundingBox().yMinimum(),
                    geom.boundingBox().xMaximum(),
                    geom.boundingBox().yMaximum(),
                ],
            }
        return {
            "type": geom_type,
            "wkb_type": wkb_type_name,
            "wkt": geom.asWkt(precision=precision),
        }

    @command
    def get_layer_features(
        self, layer_id, limit=10, offset=0, expression=None, include_geometry=False, **kwargs
    ):
        limit = validate_int_range(limit, "limit", 0, MAX_FEATURE_LIMIT)
        offset = validate_int_range(offset, "offset", 0, MAX_FEATURE_OFFSET)
        layer = self._get_vector_layer(layer_id)

        field_names = [field.name() for field in layer.fields()]
        feature_count = layer.featureCount()
        deadline = self._make_deadline("get_layer_features")

        request = QgsFeatureRequest()
        matched = feature_count
        needs_geometry = False
        if expression:
            expr = self._check_filter_expression(layer, expression)
            needs_geometry = bool(expr.needsGeometry())
            request.setFilterExpression(expression)
            # featureCount() is the whole layer. Report what the expression
            # selects too, since that is what limit and offset page through.
            counter = QgsFeatureRequest().setFilterExpression(expression)
            counter.setNoAttributes()
            if not needs_geometry and FEATURE_REQ_NO_GEOMETRY is not None:
                counter.setFlags(FEATURE_REQ_NO_GEOMETRY)
            matched = 0
            for _ in layer.getFeatures(counter):
                deadline.check()
                matched += 1

        if not include_geometry and not needs_geometry and FEATURE_REQ_NO_GEOMETRY is not None:
            request.setFlags(FEATURE_REQ_NO_GEOMETRY)
        request.setLimit(offset + limit)

        # Decimals for point WKT: 3 is a millimetre in metres but ~55 m in
        # degrees, so geographic coordinates keep 7 (~1 cm).
        precision = 7 if layer.crs().isGeographic() else 3
        features = []
        skipped = 0
        for feature in layer.getFeatures(request):
            deadline.check()
            if skipped < offset:
                skipped += 1
                continue
            if len(features) >= limit:
                break

            # Phase 1C: Flatten to {"_fid": id, ...attrs} instead of nested "attributes"
            feature_obj = {"_fid": feature.id()}
            for field_name in field_names:
                feature_obj[field_name] = self._convert_attribute(feature.attribute(field_name))

            if include_geometry and feature.hasGeometry():
                feature_obj["_geometry"] = self._serialize_feature_geometry(
                    feature.geometry(), precision
                )

            features.append(feature_obj)

        # Phase 1B: Stripped layer_id, layer_name, geometry_included
        return {
            # Features in the layer, whether or not the expression selects them.
            "feature_count": feature_count,
            # Features the expression selects (the layer total when there is none).
            "matched": matched,
            "fields": field_names,
            "features": features,
            # What coordinates in _geometry are in.
            "crs": layer.crs().authid(),
        }

    def _numeric_field_stats(self, features, field_idx, deadline=None):
        """Compute count, sum, mean, min, max, and population stdev in one pass."""
        if deadline is None:
            deadline = self._make_deadline("get_field_statistics")
        count = 0
        total = 0
        mean = 0.0
        m2 = 0.0
        min_val = None
        max_val = None

        for feature in features:
            deadline.check()
            val = self._convert_attribute(feature.attribute(field_idx))
            if (
                val is None
                or isinstance(val, bool)
                or not isinstance(val, (int, float))
                or math.isnan(val)
            ):
                continue
            x = float(val)
            count += 1
            total += val
            delta = x - mean
            mean += delta / count
            m2 += delta * (x - mean)
            if min_val is None or val < min_val:
                min_val = val
            if max_val is None or val > max_val:
                max_val = val

        if count == 0:
            return {"count": 0}
        return {
            "count": count,
            "sum": total,
            "mean": mean,
            "min": min_val,
            "max": max_val,
            "stdev": math.sqrt(max(0.0, m2) / count),
        }

    def _categorical_field_stats(self, features, field_idx, deadline=None):
        """Count non-null values and collect up to 50 sorted distinct values in one pass."""
        if deadline is None:
            deadline = self._make_deadline("get_field_statistics")
        count = 0
        seen = set()
        distinct_truncated = False
        for feature in features:
            deadline.check()
            val = self._convert_attribute(feature.attribute(field_idx))
            if val is None:
                continue
            count += 1
            text = str(val)
            if text not in seen:
                if len(seen) < MAX_UNIQUE_VALUES:
                    seen.add(text)
                else:
                    distinct_truncated = True
        # Sorted before the slice: a set has no order, so the same call
        # returned a different 50 values each time.
        unique = sorted(seen)
        result = {
            "count": count,
            "distinct_count": len(unique),
            "distinct_values": unique[:50],
        }
        if distinct_truncated:
            result["distinct_truncated"] = True
        return result

    @command
    def get_field_statistics(self, layer_id, field_name, **kwargs):
        layer = self._get_vector_layer(layer_id)

        field_idx = self._field_index(layer, field_name)

        field = layer.fields().at(field_idx)
        is_numeric = field.isNumeric()

        request = QgsFeatureRequest()
        if FEATURE_REQ_NO_GEOMETRY is not None:
            request.setFlags(FEATURE_REQ_NO_GEOMETRY)
        request.setSubsetOfAttributes([field_idx])

        # Phase 1B: Stripped layer_id, field_name
        stats = {"is_numeric": is_numeric}
        deadline = self._make_deadline("get_field_statistics")
        features = layer.getFeatures(request)
        if is_numeric:
            stats.update(self._numeric_field_stats(features, field_idx, deadline=deadline))
        else:
            stats.update(self._categorical_field_stats(features, field_idx, deadline=deadline))

        return stats

    @command
    def add_features(self, layer_id, features, crs=None, **kwargs):
        """Add features; geometry_wkt is in *crs* when given, else the layer CRS."""
        if not isinstance(features, list):
            raise CommandError("features must be a list")
        validate_list_length(features, MAX_FEATURE_BATCH, "features")
        layer = self._get_vector_layer(layer_id)
        to_layer = None
        if crs:
            src = self._parse_crs(crs)
            if src != layer.crs():
                to_layer = QgsCoordinateTransform(src, layer.crs(), QgsProject.instance())
        deadline = self._make_deadline("add_features")
        fields = layer.fields()
        field_indices = {}
        layer_geom_type = layer.geometryType()
        layer_wkb_type = layer.wkbType()
        warnings = []
        qgs_features = []
        for i, feat_data in enumerate(features):
            deadline.check()
            self._check_item_keys(feat_data, ("attributes", "geometry_wkt"), label=f"Feature {i}")
            f = QgsFeature(fields)
            attrs = self._attributes_dict(feat_data, f"Feature {i}")
            for field_name, value in attrs.items():
                idx = self._resolve_field_index(fields, field_indices, field_name, f"Feature {i}")
                f.setAttribute(idx, value)
            wkt = feat_data.get("geometry_wkt")
            if wkt is not None:
                geom, geom_warnings = self._parse_feature_geometry(
                    i,
                    wkt,
                    layer,
                    crs,
                    to_layer,
                    layer_geom_type=layer_geom_type,
                    layer_wkb_type=layer_wkb_type,
                )
                if geom is not None:
                    warnings.extend(geom_warnings)
                    f.setGeometry(geom)
            qgs_features.append(f)

        # An open edit session owns the layer: writing straight to the provider
        # would land underneath the buffer and be lost on rollback.
        if layer.isEditable():
            if not layer.addFeatures(qgs_features):
                raise CommandError("Failed to add features to the edit buffer")
            count = len(qgs_features)
        else:
            _, added = self._provider_mutate(
                layer, lambda dp: dp.addFeatures(qgs_features), "Failed to add features"
            )
            count = len(added)
        layer.updateExtents()
        layer.triggerRepaint()
        response = {"added": count, "buffered": layer.isEditable()}
        if warnings:
            response["warnings"] = warnings
        return response

    @classmethod
    def _parse_feature_geometry(
        cls, i, wkt, layer, crs, to_layer, layer_geom_type=None, layer_wkb_type=None
    ):
        """Parse, validate, and optionally transform *wkt* for feature *i*."""
        if not isinstance(wkt, str):
            raise CommandError(f"Feature {i}: invalid geometry_wkt: {wkt!r}")
        if not wkt:
            return None, []
        geom = QgsGeometry.fromWkt(wkt)
        if geom.isNull():
            raise CommandError(f"Feature {i}: invalid geometry_wkt: {wkt!r}")
        geom_warnings = cls._geometry_warnings(
            i,
            geom,
            layer,
            layer_geom_type=layer_geom_type,
            layer_wkb_type=layer_wkb_type,
        )
        if to_layer is not None:
            try:
                geom.transform(to_layer)
            except QgsCsException as exc:
                raise CommandError(
                    f"Feature {i}: failed to transform geometry from {crs} to "
                    f"{layer.crs().authid()}: {exc}"
                ) from exc
        return geom, geom_warnings

    @staticmethod
    def _attributes_dict(item, label):
        """The item's 'attributes' mapping ({} when absent); anything else is refused."""
        attrs = item.get("attributes", {})
        if not isinstance(attrs, dict):
            raise CommandError(
                f"{label}: 'attributes' must be an object, got {type(attrs).__name__}"
            )
        return attrs

    @staticmethod
    def _geometry_warnings(i, geom, layer, layer_geom_type=None, layer_wkb_type=None):
        """Refuse a geometry type the layer cannot hold; list what else is off.

        The WKT used to be stored as given: a bowtie polygon (whose area is then
        0) or 2D coordinates on a Z layer went in without a word.
        """
        if layer_geom_type is None:
            layer_geom_type = layer.geometryType()
        # A generic GEOMETRY column (or GeometryCollection layer) holds any type.
        if layer_geom_type not in (GEOM_UNKNOWN, geom.type()):
            raise CommandError(
                f"Feature {i}: {QgsWkbTypes.geometryDisplayString(geom.type())} geometry "
                f"on a {QgsWkbTypes.geometryDisplayString(layer_geom_type)} layer"
            )
        warnings = []
        if not geom.isGeosValid():
            warnings.append(
                f"Feature {i}: invalid geometry (e.g. self-intersecting); areas and "
                "overlays computed on it are unreliable"
            )
        if layer_wkb_type is None:
            layer_wkb_type = layer.wkbType()
        if QgsWkbTypes.hasZ(layer_wkb_type) and not QgsWkbTypes.hasZ(geom.wkbType()):
            warnings.append(f"Feature {i}: 2D geometry on a layer with Z; Z is not set")
        return warnings

    @classmethod
    def _fetch_existing_fids(cls, layer, fids, deadline=None):
        """Return the subset of *fids* present in *layer* using one batched query."""
        fids = cls._require_int_list(fids, "fids")
        unique_fids = list(dict.fromkeys(fids))
        if not unique_fids:
            return set()
        request = QgsFeatureRequest()
        request.setFilterFids(unique_fids)
        request.setNoAttributes()
        if REQ_NO_GEOMETRY is not None:
            request.setFlags(REQ_NO_GEOMETRY)
        existing = set()
        for feat in layer.getFeatures(request):
            if deadline is not None:
                deadline.check()
            existing.add(feat.id())
        return existing

    @staticmethod
    def _resolve_field_index(fields, cache, field_name, label):
        """Return the cached index of *field_name* in *fields*, or raise CommandError."""
        idx = cache.get(field_name)
        if idx is None:
            idx = fields.indexOf(field_name)
            if idx < 0:
                names = [fld.name() for fld in fields]
                raise CommandError(f"{label}: no field '{field_name}' in layer (fields: {names})")
            cache[field_name] = idx
        return idx

    @command
    def update_features(self, layer_id, updates, **kwargs):
        if not isinstance(updates, list):
            raise CommandError("updates must be a list")
        validate_list_length(updates, MAX_FEATURE_BATCH, "updates")
        layer = self._get_vector_layer(layer_id)
        deadline = self._make_deadline("update_features")
        for i, upd in enumerate(updates):
            deadline.check()
            self._check_item_keys(
                upd, ("fid", "attributes"), required=("fid",), label=f"Update {i}"
            )
        existing_fids = self._fetch_existing_fids(
            layer, [upd["fid"] for upd in updates], deadline=deadline
        )
        fields = layer.fields()
        field_indices = {}
        attr_map = {}
        for i, upd in enumerate(updates):
            deadline.check()
            fid = upd["fid"]
            if fid not in existing_fids:
                raise CommandError(f"Update {i}: no feature with fid {fid} in layer")
            attrs = self._attributes_dict(upd, f"Update {i}")
            field_map = {
                self._resolve_field_index(fields, field_indices, field_name, f"Update {i}"): value
                for field_name, value in attrs.items()
            }
            if field_map:
                attr_map.setdefault(fid, {}).update(field_map)

        if attr_map:
            if layer.isEditable():
                for applied, (fid, field_map) in enumerate(attr_map.items()):
                    deadline.check()
                    for idx, value in field_map.items():
                        deadline.check()
                        if not layer.changeAttributeValue(fid, idx, value):
                            raise CommandError(
                                f"Failed to update fid {fid} in the edit buffer; "
                                f"{applied} of {len(attr_map)} features applied, "
                                "rollback_edits to discard"
                            )
            else:
                self._provider_mutate(
                    layer,
                    lambda dp: dp.changeAttributeValues(attr_map),
                    "Failed to update features",
                )
            layer.triggerRepaint()
        return {"updated": len(attr_map), "buffered": layer.isEditable()}

    @command
    def delete_features(self, layer_id, fids=None, expression=None, **kwargs):
        layer = self._get_vector_layer(layer_id)

        if fids is not None and expression:
            # fids used to win silently, deleting a set the caller did not filter.
            raise CommandError("Pass fids or expression, not both")
        if fids is not None:
            if isinstance(fids, (list, tuple)):
                validate_list_length(fids, MAX_FEATURE_BATCH, "fids")
            target_fids = self._require_int_list(fids, "fids")
        elif expression:
            expr = self._check_filter_expression(layer, expression)
            request = QgsFeatureRequest().setFilterExpression(expression)
            request.setNoAttributes()
            if not expr.needsGeometry() and FEATURE_REQ_NO_GEOMETRY is not None:
                request.setFlags(FEATURE_REQ_NO_GEOMETRY)
            deadline = self._make_deadline("delete_features")
            target_fids = []
            for feat in layer.getFeatures(request):
                deadline.check()
                if len(target_fids) >= MAX_FEATURE_BATCH:
                    raise CommandError(
                        f"delete_features expression matched more than {MAX_FEATURE_BATCH:,} "
                        "features; narrow the expression or delete in batches"
                    )
                target_fids.append(feat.id())
        else:
            raise CommandError("Either fids or expression must be provided")

        before = layer.featureCount()
        if layer.isEditable():
            if not layer.deleteFeatures(target_fids):
                raise CommandError(
                    f"Failed to delete features{self._provider_error(layer.dataProvider())}"
                )
        else:
            self._provider_mutate(
                layer, lambda dp: dp.deleteFeatures(target_fids), "Failed to delete features"
            )
        layer.updateExtents()
        layer.triggerRepaint()
        after = layer.featureCount()
        deleted = (before - after) if (before >= 0 and after >= 0) else len(target_fids)
        return {
            "requested": len(target_fids),
            # Measured, not assumed: a fid that matched nothing deletes nothing.
            "deleted": deleted,
            "buffered": layer.isEditable(),
        }

    # --- Edit sessions -----------------------------------------------------

    @command
    def start_editing(self, layer_id, **kwargs):
        layer = self._get_vector_layer(layer_id)
        if layer.isEditable():
            return {"ok": True, "editing": True, "already_editing": True}
        if not layer.startEditing():
            raise CommandError(f"Failed to start editing '{layer.name()}' (read-only provider?)")
        return {"ok": True, "editing": True, "already_editing": False}

    @command
    def commit_edits(self, layer_id, **kwargs):
        layer = self._get_vector_layer(layer_id)
        if not layer.isEditable():
            raise CommandError(f"Layer '{layer.name()}' is not in edit mode")
        if not layer.commitChanges():
            errors = "; ".join(layer.commitErrors())
            raise CommandError(f"Commit failed: {errors}")
        layer.triggerRepaint()
        return {"ok": True, "editing": layer.isEditable()}

    @command
    def rollback_edits(self, layer_id, **kwargs):
        layer = self._get_vector_layer(layer_id)
        if not layer.isEditable():
            raise CommandError(f"Layer '{layer.name()}' is not in edit mode")
        if not layer.rollBack():
            raise CommandError(f"Rollback failed for '{layer.name()}'")
        layer.triggerRepaint()
        return {"ok": True, "editing": layer.isEditable()}

    @command
    def get_edit_status(self, layer_id, **kwargs):
        layer = self._get_vector_layer(layer_id)
        stack = layer.undoStack()
        status = {
            "layer_id": layer.id(),
            "name": layer.name(),
            "editable": layer.isEditable(),
            "modified": layer.isModified(),
            "can_undo": stack.canUndo(),
            "can_redo": stack.canRedo(),
            "undo_steps": stack.index(),
        }
        buf = layer.editBuffer()
        if buf is not None:
            status["pending"] = {
                "added": len(buf.addedFeatures()),
                "deleted": len(buf.deletedFeatureIds()),
                "changed_attributes": len(buf.changedAttributeValues()),
                "changed_geometries": len(buf.changedGeometries()),
            }
        return status

    def _step_undo_stack(self, layer_id, steps, redo):
        steps = validate_int_range(steps, "steps", MIN_UNDO_STEPS, MAX_UNDO_STEPS)
        layer = self._get_vector_layer(layer_id)
        stack = layer.undoStack()
        done = 0
        for _ in range(steps):
            if redo:
                if not stack.canRedo():
                    break
                stack.redo()
            else:
                if not stack.canUndo():
                    break
                stack.undo()
            done += 1
        layer.triggerRepaint()
        return {
            "redone" if redo else "undone": done,
            "requested": steps,
            "can_undo": stack.canUndo(),
            "can_redo": stack.canRedo(),
        }

    @command
    def undo_edits(self, layer_id, steps=1, **kwargs):
        return self._step_undo_stack(layer_id, steps, redo=False)

    @command
    def redo_edits(self, layer_id, steps=1, **kwargs):
        return self._step_undo_stack(layer_id, steps, redo=True)

    @command
    def update_feature_geometry(self, layer_id, updates, **kwargs):
        if not isinstance(updates, list):
            raise CommandError("updates must be a list")
        validate_list_length(updates, MAX_FEATURE_BATCH, "updates")
        layer = self._get_vector_layer(layer_id)
        deadline = self._make_deadline("update_feature_geometry")
        for i, upd in enumerate(updates):
            deadline.check()
            self._check_item_keys(
                upd,
                ("fid", "geometry_wkt"),
                required=("fid", "geometry_wkt"),
                label=f"Update {i}",
            )
        existing_fids = self._fetch_existing_fids(
            layer, [upd["fid"] for upd in updates], deadline=deadline
        )
        geom_map = {}
        warnings = []
        for i, upd in enumerate(updates):
            deadline.check()
            fid = upd["fid"]
            if fid not in existing_fids:
                raise CommandError(f"Update {i}: no feature with fid {fid} in layer")
            wkt = upd["geometry_wkt"]
            if not isinstance(wkt, str) or not wkt.strip():
                raise CommandError(f"Update {i}: invalid geometry_wkt: {wkt!r}")
            geom = QgsGeometry.fromWkt(wkt)
            if geom.isNull():
                raise CommandError(f"Update {i}: invalid geometry_wkt: {wkt!r}")
            warnings.extend(self._geometry_warnings(i, geom, layer))
            geom_map[fid] = geom

        if geom_map:
            if layer.isEditable():
                for applied, (fid, geom) in enumerate(geom_map.items()):
                    deadline.check()
                    if not layer.changeGeometry(fid, geom):
                        raise CommandError(
                            f"Failed to update geometry for fid {fid}; "
                            f"{applied} of {len(geom_map)} applied, rollback_edits to discard"
                        )
            else:
                self._provider_mutate(
                    layer,
                    lambda dp: dp.changeGeometryValues(geom_map),
                    "Failed to update geometries",
                )
            layer.updateExtents()
            layer.triggerRepaint()
        response = {"updated": len(geom_map), "buffered": layer.isEditable()}
        if warnings:
            response["warnings"] = warnings
        return response

    @command
    def select_features(self, layer_id, expression=None, fids=None, **kwargs):
        layer = self._get_vector_layer(layer_id)

        if fids is not None:
            fids = self._require_int_list(fids, "fids")
            layer.selectByIds(fids)
        elif expression:
            self._check_filter_expression(layer, expression)
            layer.selectByExpression(expression)
        else:
            raise CommandError("Either fids or expression must be provided")

        return {"selected": layer.selectedFeatureCount()}

    @command
    def get_selection(self, layer_id, limit=MAX_SELECTION_FIDS, **kwargs):
        limit = validate_int_range(limit, "limit", 0, MAX_SELECTION_FIDS)
        layer = self._get_vector_layer(layer_id)
        count = layer.selectedFeatureCount()
        deadline = self._make_deadline("get_selection")
        fids = []
        truncated = False
        for fid in layer.selectedFeatureIds():
            deadline.check()
            if len(fids) >= limit:
                truncated = True
                break
            fids.append(fid)
        return {
            "fids": fids,
            "count": count,
            "truncated": truncated,
        }

    @command
    def clear_selection(self, layer_id, **kwargs):
        layer = self._get_vector_layer(layer_id)
        layer.removeSelection()
        return {"ok": True}

    @command
    def add_field(self, layer_id, field_name, field_type, length=None, precision=None, **kwargs):
        """Add a field to a vector layer."""
        self._require_str(field_name, "field_name")
        self._require_str(field_type, "field_type")
        layer = self._get_vector_layer(layer_id)

        # An unknown type used to become a string field without a word.
        canonical_type = self._pick(_FIELD_TYPE_MAP, field_type.lower(), "field_type")
        field = make_field(field_name, canonical_type, field_type, length or 0, precision or 0)

        self._provider_mutate(
            layer,
            lambda dp: dp.addAttributes([field]),
            f"Failed to add field: {field_name}",
            update_fields=True,
        )
        return {"ok": True, "field_name": field_name}

    @command
    def delete_field(self, layer_id, field_name, **kwargs):
        """Delete a field from a vector layer."""
        layer = self._get_vector_layer(layer_id)
        idx = self._field_index(layer, field_name)
        self._provider_mutate(
            layer,
            lambda dp: dp.deleteAttributes([idx]),
            f"Failed to delete field: {field_name}",
            update_fields=True,
        )
        return {"ok": True, "field_name": field_name}

    @command
    def rename_field(self, layer_id, old_name, new_name, **kwargs):
        """Rename a field in a vector layer."""
        layer = self._get_vector_layer(layer_id)
        idx = self._field_index(layer, old_name)
        self._provider_mutate(
            layer,
            lambda dp: dp.renameAttributes({idx: new_name}),
            f"Failed to rename field: {old_name}",
            update_fields=True,
        )
        return {"ok": True, "old_name": old_name, "new_name": new_name}

    @staticmethod
    def _measurement_metadata(layer, expression):
        """Describe units/ellipsoid for geometry measurement expressions."""
        measurement = {}
        if re.search(r"\$(area|length|perimeter)\b", expression):
            # $area/$length follow the project's units and ellipsoid, not the
            # layer's - say which, since the field name often claims otherwise.
            project = QgsProject.instance()
            measurement.update(
                ellipsoid=project.ellipsoid(),
                area_units=QgsUnitTypes.encodeUnit(project.areaUnits()),
                distance_units=QgsUnitTypes.encodeUnit(project.distanceUnits()),
            )
        if _measures_geometry(expression):
            # The function forms are planimetric in the geometry's CRS (the
            # layer's for $geometry): square degrees on a geographic layer.
            measurement["planimetric_units"] = QgsUnitTypes.encodeUnit(layer.crs().mapUnits())
        return measurement

    def _prepare_calc_field(self, layer, field_name, field_type, length, precision):
        """Validate target field inputs before editing; return ``(idx, new_field)``."""
        if not isinstance(field_name, str) or not field_name.strip():
            raise CommandError("field_name must be a non-empty string")
        idx = layer.fields().indexOf(field_name)
        if idx >= 0:
            return idx, None
        if not isinstance(field_type, str):
            raise CommandError(
                f"Unknown field_type: {field_type!r}. Use one of {sorted(_FIELD_TYPE_MAP)}"
            )
        canonical_type = self._pick(_FIELD_TYPE_MAP, field_type.lower(), "field_type")
        new_field = make_field(field_name, canonical_type, field_type, length or 0, precision or 0)
        return -1, new_field

    @staticmethod
    def _all_attributes_markers():
        """Return PyQGIS wildcard strings used by ``QgsExpression.referencedColumns()``."""
        markers = {"#!allattributes!#"}
        for cls, attr in (
            (QgsFeatureRequest, "ALL_ATTRIBUTES"),
            (QgsFeatureRequest, "AllAttributes"),
            (QgsExpression, "AllAttributes"),
        ):
            val = getattr(cls, attr, None)
            if isinstance(val, str):
                markers.add(val)
        return markers

    @classmethod
    def _calc_feature_request(cls, layer, expr):
        """Build a ``QgsFeatureRequest`` trimmed to what *expr* actually reads."""
        request = QgsFeatureRequest()
        if not expr.needsGeometry() and FEAT_REQ_NO_GEOMETRY is not None:
            request.setFlags(FEAT_REQ_NO_GEOMETRY)
        cols = expr.referencedColumns()
        if not cols:
            request.setNoAttributes()
        elif not cls._all_attributes_markers().intersection(cols):
            request.setSubsetOfAttributes(sorted(cols), layer.fields())
        return request

    def _write_calc_results(self, layer, field_name, idx, new_field, evaluated):
        """Create *new_field* if needed and batch-write *evaluated* values, cleaning up on failure."""
        if new_field is not None:
            self._provider_mutate(
                layer,
                lambda dp: dp.addAttributes([new_field]),
                f"Failed to add field: {field_name}",
            )
            layer.updateFields()
            idx = layer.fields().indexOf(field_name)
            if idx < 0:
                raise CommandError(f"Failed to add field: {field_name}")

        if evaluated:
            attr_map = {fid: {idx: val} for fid, val in evaluated.items()}
            try:
                self._provider_mutate(
                    layer,
                    lambda dp: dp.changeAttributeValues(attr_map),
                    f"Failed to update field '{field_name}'",
                )
            except BaseException:
                if new_field is not None:
                    # Clean up the newly added field so a failed write does not
                    # leave an orphaned column on the layer.
                    with contextlib.suppress(Exception):
                        layer.dataProvider().deleteAttributes([idx])
                        layer.updateFields()
                raise
            layer.triggerRepaint()

    @command
    def field_calculator(
        self,
        layer_id,
        field_name,
        expression,
        field_type="double",
        length=0,
        precision=0,
        **kwargs,
    ):
        """Add (if missing) and populate a field from a QGIS expression, in-place."""
        layer = self._get_vector_layer(layer_id)
        # Everything that can refuse the call runs before starting an edit
        # session or changing the schema.
        if layer.isEditable():
            raise CommandError(
                f"'{layer.name()}' has an open edit session; commit_edits or rollback_edits first"
            )
        self._check_filter_expression(layer, expression)
        idx, new_field = self._prepare_calc_field(layer, field_name, field_type, length, precision)
        created = new_field is not None

        expr = QgsExpression(expression)
        ctx = QgsExpressionContext()
        ctx.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
        expr.prepare(ctx)

        # Evaluate before touching the schema or provider so an exception in
        # expression evaluation never leaves an orphaned column behind.
        deadline = self._make_deadline("field_calculator")
        request = self._calc_feature_request(layer, expr)
        evaluated = {}
        failed = 0
        first_error = None
        for feat in layer.getFeatures(request):
            deadline.check()
            ctx.setFeature(feat)
            val = expr.evaluate(ctx)
            # A feature the expression fails on keeps its old value; count it
            # and keep the first reason instead of skipping it unseen.
            if expr.hasEvalError():
                failed += 1
                if first_error is None:
                    first_error = f"fid {feat.id()}: {expr.evalErrorString()}"
                continue
            evaluated[feat.id()] = val

        self._write_calc_results(layer, field_name, idx, new_field, evaluated)

        response = {
            "ok": True,
            "field_name": field_name,
            "created": created,
            "updated": len(evaluated),
            "failed": failed,
        }
        if first_error:
            response["first_error"] = first_error
        measurement = self._measurement_metadata(layer, expression)
        if measurement:
            response["measurement"] = measurement
        return response

    @command
    def get_unique_values(self, layer_id, field, limit=1000, **kwargs):
        """Return distinct values of a field (limit -1 caps at MAX_UNIQUE_VALUES)."""
        limit = resolve_row_limit(limit, MAX_UNIQUE_VALUES, "limit")
        layer = self._get_vector_layer(layer_id)
        idx = self._field_index(layer, field)
        deadline = self._make_deadline("get_unique_values")
        # Two past the limit (room for NULL plus one), so a capped list says so
        # instead of reading as the whole set.
        raw = layer.uniqueValues(idx, limit + 2)
        values = []
        has_null = False
        for v in raw:
            deadline.check()
            if v is None or str(v) == "NULL":
                has_null = True
            else:
                values.append(self._convert_attribute(v))
        truncated = len(values) > limit
        with contextlib.suppress(TypeError):
            values = sorted(values, key=lambda x: (str(type(x)), x))
        values = values[:limit]
        # NULL is dropped from values; say whether the field has any.
        if truncated and not has_null:
            # A capped sample can miss NULL, so ask for one directly.
            request = QgsFeatureRequest().setFilterExpression(
                f"{QgsExpression.quotedColumnRef(field)} IS NULL"
            )
            request.setLimit(1)
            has_null = any(True for _ in layer.getFeatures(request))
        return {
            "field": field,
            "values": values,
            "count": len(values),
            "truncated": truncated,
            "has_null": has_null,
        }

    @command
    def validate_expression(self, expression, layer_id=None, **kwargs):
        self._require_str(expression, "expression")
        expr = QgsExpression(expression)
        result = {
            "valid": not expr.hasParserError(),
            "referenced_columns": list(expr.referencedColumns()),
        }
        if expr.hasParserError():
            result["error"] = expr.parserErrorString()

        if layer_id:
            # Skipping an unknown layer dropped the column check and said valid.
            layer = self._get_vector_layer(layer_id)
            context = QgsExpressionContext()
            context.appendScope(QgsExpressionContextUtils.layerScope(layer))
            expr.prepare(context)
            if expr.hasEvalError():
                result["valid"] = False
                result["eval_error"] = expr.evalErrorString()

        return result

    @command
    def evaluate_expression(self, expression, layer_id=None, **kwargs):
        """Evaluate a standalone QGIS expression to a scalar value."""
        self._require_str(expression, "expression")
        exp = QgsExpression(expression)
        context = QgsExpressionContext()
        context.appendScope(QgsExpressionContextUtils.globalScope())
        context.appendScope(QgsExpressionContextUtils.projectScope(QgsProject.instance()))
        if layer_id:
            layer = self._get_vector_layer(layer_id)
            context.appendScope(QgsExpressionContextUtils.layerScope(layer))
        value = exp.evaluate(context)
        if exp.hasParserError():
            raise CommandError(f"Parser error: {exp.parserErrorString()}")
        if exp.hasEvalError():
            raise CommandError(f"Eval error: {exp.evalErrorString()}")
        return {"expression": expression, "result": self._convert_attribute(value)}

    def _virtual_layer_definition(self, project, query, layers, geometry_field, uid_field):
        """Build a virtual layer definition and the list of source layer names."""
        from qgis.core import QgsVirtualLayerDefinition

        if layers is not None and not isinstance(layers, list):
            raise CommandError(f"layers must be a list, got {type(layers).__name__}")
        definition = QgsVirtualLayerDefinition()
        explicit = bool(layers)
        src_ids = layers or list(project.mapLayers().keys())
        sources = []
        for lid in src_ids:
            lyr = self._layer(lid)
            # A virtual layer can only join vector sources; a raster (or any
            # other layer type) makes the whole definition invalid.
            if lyr.type() != LAYER_VECTOR:
                if explicit:
                    raise CommandError(
                        f"Layer '{lyr.name()}' is not a vector layer - cannot be queried"
                    )
                continue
            if lyr.name() in sources:
                # Two sources under one table name: the query reads one of
                # them without saying which.
                raise CommandError(
                    f"Two queried layers are named '{lyr.name()}'; rename one or pass "
                    "'layers' to pick which to query"
                )
            definition.addSource(lyr.name(), lid)
            sources.append(lyr.name())
        if not sources:
            raise CommandError("No vector layers available to query")
        definition.setQuery(query)
        if geometry_field:
            definition.setGeometryField(geometry_field)
        else:
            definition.setGeometryWkbType(WKB_NO_GEOMETRY)
        if uid_field:
            definition.setUid(uid_field)
        return definition, sources

    @command
    def execute_sql(
        self,
        query,
        layers=None,
        as_layer=False,
        layer_name="sql_result",
        geometry_field=None,
        uid_field=None,
        limit=1000,
        **kwargs,
    ):
        """Run SQL across loaded layers via a virtual layer. Reference layers by name."""
        limit = resolve_row_limit(limit, MAX_SQL_ROWS, "limit")
        project = QgsProject.instance()
        definition, sources = self._virtual_layer_definition(
            project, query, layers, geometry_field, uid_field
        )
        vlayer = QgsVectorLayer(definition.toString(), layer_name, "virtual")
        if not vlayer.isValid():
            raise CommandError(
                f"Invalid SQL/virtual layer for query: {query} "
                f"(available table names: {sorted(sources)}){self._load_error(vlayer)}"
            )
        if as_layer:
            project.addMapLayer(vlayer)
            return {
                "output_layer_id": vlayer.id(),
                "name": vlayer.name(),
                "feature_count": vlayer.featureCount(),
            }
        fields = [f.name() for f in vlayer.fields()]
        deadline = self._make_deadline("execute_sql", timeout=LONG_LOOP_TIMEOUT)
        rows = []
        truncated = False
        for feat in vlayer.getFeatures():
            deadline.check()
            if len(rows) >= limit:
                truncated = True
                break
            rows.append({fn: self._convert_attribute(feat[fn]) for fn in fields})
        return {"fields": fields, "rows": rows, "count": len(rows), "truncated": truncated}

    def _identify_in_layer(self, layer, rect, to_ref, pt_geom, tolerance, limit, deadline=None):
        """(hits, truncated) for *layer* in *rect*, compared in *pt_geom*'s CRS."""
        if deadline is None:
            deadline = self._make_deadline("identify_features")
        request = QgsFeatureRequest()
        request.setFilterRect(rect)
        if tolerance == 0 and REQ_EXACT_INTERSECT is not None:
            request.setFlags(REQ_EXACT_INTERSECT)
        field_names = [f.name() for f in layer.fields()]
        feats = []
        for feat in layer.getFeatures(request):
            deadline.check()
            geom = feat.geometry()
            if geom.isEmpty():
                continue
            if to_ref is not None:
                geom = QgsGeometry(geom)
                try:
                    geom.transform(to_ref)
                except QgsCsException:
                    # This feature reaches past ref_crs; the rest still count.
                    continue
            if tolerance > 0:
                if geom.distance(pt_geom) > tolerance:
                    continue
            elif not geom.intersects(pt_geom):
                continue
            if len(feats) >= limit:
                # A hit past the limit: stop, and say the list is partial.
                return feats, True
            attrs = {
                name: self._convert_attribute(val)
                for name, val in zip(field_names, feat.attributes())
            }
            attrs["_fid"] = feat.id()
            feats.append(attrs)
        return feats, False

    @command
    def identify_features(self, point, tolerance=0.0, layer_ids=None, limit=10, crs=None, **kwargs):
        """Identify features at a point [x, y] across layers.

        The point and tolerance are in *crs* when given, else the project CRS.
        """
        tolerance = validate_non_negative_finite(tolerance, "tolerance")
        limit = validate_int_range(limit, "limit", 1, MAX_IDENTIFY_LIMIT)
        project = QgsProject.instance()
        ref_crs = self._parse_crs(crs) if crs else project.crs()
        x, y = self._parse_xy(point, "point")
        pt_geom = QgsGeometry.fromPointXY(QgsPointXY(x, y))
        if layer_ids:
            # An explicit raster used to be skipped, answering "nothing here".
            targets = [self._get_vector_layer(lid) for lid in layer_ids]
        else:
            targets = [n.layer() for n in project.layerTreeRoot().findLayers() if n.isVisible()]
        prefilter = QgsRectangle(x - tolerance, y - tolerance, x + tolerance, y + tolerance)
        deadline = self._make_deadline("identify_features")
        results = []
        skipped = []
        for layer in targets:
            deadline.check()
            if layer is None or layer.type() != LAYER_VECTOR:
                continue
            # The point and tolerance are in ref_crs; the features are in the
            # layer's. For exact point hits (tolerance == 0), transform the
            # single query point into the layer's CRS once instead of cloning
            # and reprojecting every candidate geometry. When tolerance > 0,
            # keep comparisons in ref_crs so distance uses ref_crs units.
            try:
                layer_rect = prefilter
                layer_pt = pt_geom
                to_ref = None
                if layer.crs() != ref_crs:
                    if tolerance == 0:
                        to_layer = QgsCoordinateTransform(ref_crs, layer.crs(), project)
                        if to_layer.isValid():
                            layer_rect = to_layer.transformBoundingBox(prefilter)
                            layer_pt = QgsGeometry(pt_geom)
                            layer_pt.transform(to_layer)
                    else:
                        to_project = QgsCoordinateTransform(layer.crs(), ref_crs, project)
                        if to_project.isValid():
                            to_layer = QgsCoordinateTransform(ref_crs, layer.crs(), project)
                            layer_rect = to_layer.transformBoundingBox(prefilter)
                            to_ref = to_project
                feats, truncated = self._identify_in_layer(
                    layer, layer_rect, to_ref, layer_pt, tolerance, limit, deadline=deadline
                )
            except QgsCsException:
                # The point lies outside what the layer's CRS can express; one
                # such layer used to abort the whole call.
                skipped.append({"layer_id": layer.id(), "reason": "point not transformable"})
                continue
            if feats:
                results.append(
                    {
                        "layer_id": layer.id(),
                        "name": layer.name(),
                        "features": feats,
                        "count": len(feats),
                        "truncated": truncated,
                    }
                )
        response = {"point": [x, y], "crs": ref_crs.authid(), "results": results}
        if skipped:
            response["skipped_layers"] = skipped
        return response
