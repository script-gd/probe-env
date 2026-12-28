extends Node

const TOTAL := 100_000

func _ready() -> void:
    var live := PackedInt64Array()
    var dead := PackedInt64Array()
    live.resize(TOTAL)
    dead.resize(TOTAL)
    # Force stale IDs whose slots are immediately reused by real nodes.
    for i in TOTAL:
        var retired := Node.new()
        dead[i] = retired.get_instance_id()
        retired.free()
        var current := Node.new()
        current.name = "n%d" % i
        add_child(current)
        live[i] = current.get_instance_id()
    if get_child_count() != TOTAL:
        get_tree().quit(1)
        return
    print("BENCH_SCENE live_children=", get_child_count(), " inside_tree=", get_child(0).is_inside_tree())
    # Transport is outside the timer. The extension runs synchronously during load.
    var f := FileAccess.open("res://ext/ids.bin", FileAccess.WRITE)
    if f == null:
        get_tree().quit(2)
        return
    f.store_buffer(live.to_byte_array())
    f.store_buffer(dead.to_byte_array())
    f.close()
    var status := GDExtensionManager.load_extension("res://ext/bench.gdextension")
    if status != GDExtensionManager.LOAD_STATUS_OK:
        push_error("GDExtension load failed! code %s" % status)
        get_tree().quit(3)
        return
    get_tree().quit(0)
