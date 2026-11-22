# Project selector policy for the pinned Xschem command interface.
proc zpdk45_select {library section} {
    global env
    array set counts {transistor 0 passive 0}
    for {set i 0} {$i < [xschem get instances]} {incr i} {
        set group [xschem getprop instance $i cell::zpdk45_selector]
        if {[info exists counts($group)]} {incr counts($group)}
    }
    foreach group {transistor passive} {
        if {$counts($group) > 1} {
            set message "ZPDK45 selector conflict: select only one $group section"
            # Xschem captures puts during tcleval, even in headless mode.
            # Use Tcl's original command to reach the terminal as well.
            if {[llength [info commands ::tcl::puts]]} {
                ::tcl::puts stderr $message
            } else {
                puts stderr $message
            }
            flush stderr
            # Include processing precedes subcircuit expansion, so the first
            # simulator error names the conflict rather than an unloaded DUT.
            return ".include \"$message\""
        }
    }
    foreach key {PDK_ROOT PDK} {
        if {![info exists env($key)] || $env($key) eq "" ||
            [regexp {\s} $env($key)]} {
            return "Xzpdk45_selector_error 0 zpdk45_invalid_installation_path"
        }
    }
    set path [file join $env(PDK_ROOT) $env(PDK) libs.tech ngspice $library]
    if {![file isfile $path]} {
        return "Xzpdk45_selector_error 0 zpdk45_missing_library"
    }
    return ".lib $path $section"
}
return {}
