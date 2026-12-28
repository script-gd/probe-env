extends Node

func _ready():
    var version = Engine.get_version_info()
    var actual = "editor" if OS.has_feature("editor") else ("debug" if OS.is_debug_build() else "release")
    var arch = OS.get_environment("GD_RC_ARCH")
    var expected = OS.get_environment("GD_RC_VARIANT")
    if (version.major != 4 or version.minor != 8 or version.patch != 0
            or expected != actual or not OS.has_environment("GD_RC_LOG")
            or not OS.has_feature(arch)
            or (actual != "editor" and not OS.has_feature("template_" + actual))):
        printerr("Unexpected Godot build. Required 4.8 ", expected, " ", arch, ", found ", version, " ", actual)
        get_tree().quit(2)
        return
    var status = GDExtensionManager.load_extension("res://ext/probe.gdextension")
    if status != GDExtensionManager.LOAD_STATUS_OK:
        printerr("Probe load failed for ", actual, " with status ", status)
        get_tree().quit(1)
        return
    get_tree().quit(0)
