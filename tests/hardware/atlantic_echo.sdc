create_clock -name CLOCK_50 -period 20.000 [get_ports CLOCK_50]
derive_clock_uncertainty
# Intel's IP supplies its JTAG clock and internal crossing constraints.
# Dedicated JTAG IO and external electrical timing require separate qualification.
