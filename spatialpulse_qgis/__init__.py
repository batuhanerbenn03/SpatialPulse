# -*- coding: utf-8 -*-
"""SpatialPulse - QGIS to Blender Live Bridge (GPL-2.0)."""


def classFactory(iface):
    from .bridge_plugin import SpatialPulsePlugin
    return SpatialPulsePlugin(iface)
