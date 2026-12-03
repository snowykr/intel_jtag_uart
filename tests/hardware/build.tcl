package require ::quartus::project
package require ::quartus::flow
set source_dir [file dirname [file normalize [info script]]]
project_new atlantic_echo -overwrite
set_global_assignment -name FAMILY "Cyclone V"
set_global_assignment -name DEVICE 5CEBA4F23C7
set_global_assignment -name TOP_LEVEL_ENTITY atlantic_echo
set_global_assignment -name NUM_PARALLEL_PROCESSORS 4
set_global_assignment -name PROJECT_OUTPUT_DIRECTORY output_files
set_global_assignment -name RESERVE_ALL_UNUSED_PINS "AS INPUT TRI-STATED"
set_global_assignment -name SYSTEMVERILOG_FILE [file join $source_dir atlantic_echo.sv]
set_global_assignment -name SDC_FILE [file join $source_dir atlantic_echo.sdc]
set_location_assignment PIN_M9 -to CLOCK_50
set_instance_assignment -name IO_STANDARD "3.3-V LVTTL" -to CLOCK_50
export_assignments
execute_flow -compile
project_close
