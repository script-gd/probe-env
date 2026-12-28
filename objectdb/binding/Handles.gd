extends Node

func _ready() -> void:
    var f := FileAccess.open("res://ext/parent.bin", FileAccess.WRITE)
    f.store_64(get_instance_id())
    f.close()
    var status := GDExtensionManager.load_extension("res://ext/bench.gdextension")
    if status != GDExtensionManager.LOAD_STATUS_OK or get_child_count() != 100_000:
        get_tree().quit(1)
        return
    print("BIND_SCENE live_children=", get_child_count(), " inside_tree=", get_child(0).is_inside_tree())
    get_tree().quit(0 if get_child(0).is_inside_tree() else 1)
