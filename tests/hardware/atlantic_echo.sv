// Original Intel Atlantic IP, not an emulated UART or replacement wire protocol.
// Two instances with different FIFO depths exercise discovery and flow control.
// Requested IDs are 3/7; the physical hub enumerates these as instances 0/1.
module atlantic_echo(input wire CLOCK_50);
    atlantic_echo_channel #(.INSTANCE(3), .TX_LOG2(4), .RX_LOG2(5)) first(CLOCK_50);
    atlantic_echo_channel #(.INSTANCE(7), .TX_LOG2(6), .RX_LOG2(7)) second(CLOCK_50);
endmodule

module atlantic_echo_channel #(
    parameter INSTANCE = 0,
    parameter TX_LOG2 = 6,
    parameter RX_LOG2 = 6
)(input wire clk);
    // Atlantic is not ready/valid: r_ena requests a read at this edge;
    // registered r_val/r_dat answer it for the following edge, even when
    // r_ena is then low. t_ena writes t_dat at this edge, independently of
    // the current t_dav. See the Altera Atlantic Interface specification:
    // https://cdrdv2-public.intel.com/654420/fs_atlantic.pdf
    localparam QUEUE_LOG2 = 6;
    localparam QUEUE_DEPTH = 1 << QUEUE_LOG2;
    reg [7:0] queue [0:QUEUE_DEPTH-1];
    reg [QUEUE_LOG2-1:0] read_pointer = 0;
    reg [QUEUE_LOG2-1:0] write_pointer = 0;
    reg [QUEUE_LOG2:0] count = 0;

    wire read_request, write_strobe;
    wire [7:0] write_data;
    reg read_valid = 1'b0;
    reg [7:0] read_data = 0;
    wire pop = read_request && (count != 0);

    // t_dav is lookahead backpressure, not a per-byte write handshake.
    // Reserve half of this 64-byte queue for at most 32 in-flight writes
    // after advertisement falls. This fixture assumes that bounded IP
    // pipeline; simulation fails rather than silently dropping an overflow.
    wire write_available = count < (QUEUE_DEPTH / 2);

    always @(posedge clk) begin
        read_valid <= pop;
        if (pop) begin
            read_data <= queue[read_pointer];
            read_pointer <= read_pointer + 1'b1;
        end
        if (write_strobe) begin
            queue[write_pointer] <= write_data;
            write_pointer <= write_pointer + 1'b1;
        end
        case ({write_strobe, pop})
            2'b10: count <= count + 1'b1;
            2'b01: count <= count - 1'b1;
            default: count <= count;
        endcase

`ifndef SYNTHESIS
        if (write_strobe && (count == QUEUE_DEPTH) && !pop)
            $fatal(1, "Atlantic echo queue overflow (instance %0d)", INSTANCE);
        if (count > QUEUE_DEPTH)
            $fatal(1, "Atlantic echo queue count invalid (instance %0d)", INSTANCE);
`endif
    end

    alt_jtag_atlantic #(
        .INSTANCE_ID(INSTANCE),
        .LOG2_TXFIFO_DEPTH(TX_LOG2),
        .LOG2_RXFIFO_DEPTH(RX_LOG2),
        .SLD_AUTO_INSTANCE_INDEX("NO")
    ) uart (
        .clk(clk), .rst_n(1'b1),
        .r_ena(read_request), .r_val(read_valid), .r_dat(read_data),
        .t_ena(write_strobe), .t_dav(write_available), .t_dat(write_data),
        .t_pause()
    );
endmodule
