extends Node

func _ready():
    var version = Engine.get_version_info()
    if not OS.is_debug_build() or not OS.has_feature("editor") or version.major != 4 or version.minor != 8 or not OS.has_environment("GD_RC_LOG"):
        printerr("Use run.py with a verified 4.8 editor")
        get_tree().quit(2)
        return
    var status = GDExtensionManager.load_extension("res://ext/probe.gdextension")
    get_tree().quit(0 if status == GDExtensionManager.LOAD_STATUS_OK else 1)
