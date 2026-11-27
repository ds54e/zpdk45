# Project selector policy for the pinned Xschem command interface.
proc zpdk45_select {library section {second {}}} {
    global env
    set groups {@GROUPS@}
    foreach group $groups {set counts($group) 0}
    set thresholds {}
    set transistor 0
    for {set i 0} {$i < [xschem get instances]} {incr i} {
        set threshold [xschem getprop instance $i cell::threshold_family]
        if {$threshold ne ""} {dict set thresholds $threshold 1}
        set group [xschem getprop instance $i cell::zpdk45_selector]
        if {$group eq "transistor" &&
            [xschem getprop instance $i cell::selector_library] eq $library} {
            set transistor 1
        }
        if {[info exists counts($group)]} {incr counts($group)}
    }
    foreach group $groups {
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
    if {($second ne "" && $section ne "tt") ||
        ($transistor && [dict size $thresholds] > 1 && $second eq "")} {
        return ".include \"ZPDK45 unsupported mixed Vt section $library $section\""
    }
    set lines {}
    foreach file [list $library $second] {
        if {$file eq ""} {continue}
        set path [file join $env(PDK_ROOT) $env(PDK) libs.tech ngspice $file]
        if {![file isfile $path]} {
            return "Xzpdk45_selector_error 0 zpdk45_missing_library"
        }
        lappend lines ".lib $path $section"
    }
    return [join $lines "\n"]
}
return {}
