`timescale 1ns/1ps

module tb_atlantic_echo;
    reg clk = 0;
    always #5 clk = !clk;

    // Exercise the synthesis top, including both real primitive instances.
    atlantic_echo dut(.CLOCK_50(clk));

    initial begin
        wait (dut.first.uart.done && dut.second.uart.done);
        $display("PASS: both Atlantic echo channels returned all 256 bytes");
        $finish;
    end

    initial begin
        #50000;
        $fatal(1, "Atlantic echo simulation timed out");
    end
endmodule

// SIMULATION PRIMITIVE MODEL ONLY. Never include this file in Quartus sources.
// This models the public Atlantic interface, not JTAG or the silicon FIFO:
// - r_ena at edge N requests a response consumed at edge N+1, regardless
//   of r_ena at N+1; it is not a ready signal for the current r_val.
// - t_ena is a write strobe; t_dav only controls admission into a pipeline.
// Twenty-four writes can remain in flight after t_dav falls, within the
// fixture's documented 32-write reserve. No private RTL is used here.
module alt_jtag_atlantic #(
    parameter INSTANCE_ID = 0,
    parameter LOG2_TXFIFO_DEPTH = 6,
    parameter LOG2_RXFIFO_DEPTH = 6,
    parameter SLD_AUTO_INSTANCE_INDEX = "YES"
)(
    input wire clk,
    input wire rst_n,
    output reg r_ena = 0,
    input wire r_val,
    input wire [7:0] r_dat,
    output reg t_ena = 0,
    input wire t_dav,
    output reg [7:0] t_dat = 0,
    output wire t_pause
);
    localparam PIPELINE_DEPTH = 24;
    reg [PIPELINE_DEPTH-1:0] pipeline_valid = 0;
    reg [7:0] pipeline_data [0:PIPELINE_DEPTH-1];
    reg [7:0] expected_queue [0:255];
    reg pending_response = 0;
    reg [7:0] pending_data = 0;
    reg previous_request = 0;
    reg pop;
    reg done = 0;
    reg [31:0] random_state;
    integer cycle;
    integer index;
    integer issued = 0;
    integer accepted = 0;
    integer received = 0;
    integer queued = 0;
    integer queue_head = 0;
    integer queue_tail = 0;
    integer max_queued = 0;
    integer responses_without_request = 0;
    integer consecutive_requests = 0;
    integer simultaneous_push_pop = 0;
    integer writes_after_backpressure = 0;
    integer empty_requests = 0;

    assign t_pause = 1'b0;

    initial begin
        if (SLD_AUTO_INSTANCE_INDEX != "NO")
            $fatal(1, "Fixture must retain explicit requested instance IDs");
        case (INSTANCE_ID)
            3: if (LOG2_TXFIFO_DEPTH != 4 || LOG2_RXFIFO_DEPTH != 5)
                $fatal(1, "First instance FIFO parameters changed");
            7: if (LOG2_TXFIFO_DEPTH != 6 || LOG2_RXFIFO_DEPTH != 7)
                $fatal(1, "Second instance FIFO parameters changed");
            default: $fatal(1, "Unexpected requested Atlantic instance ID");
        endcase
        random_state = 32'h4a746167 ^ INSTANCE_ID;

        for (cycle = 0; cycle < 2000 && received < 256; cycle = cycle + 1) begin
            @(negedge clk);
            random_state = random_state * 32'd1664525 + 32'd1013904223;

            // Empty reads first, then no draining so backpressure must occur.
            // Alternating requests explicitly deassert r_ena on response edges;
            // the following burst requires back-to-back registered responses.
            if (cycle < 4)
                r_ena = cycle % 2;
            else if (cycle < 100)
                r_ena = 0;
            else if (cycle < 140)
                r_ena = cycle % 2;
            else if (cycle < 180)
                r_ena = 1;
            else
                r_ena = random_state[2:0] != 0;

            // Deliver admitted writes even if t_dav is NOW low. Gating this
            // output with t_dav would hide the old fixture's handshake bug.
            t_ena = pipeline_valid[PIPELINE_DEPTH-1];
            t_dat = pipeline_data[PIPELINE_DEPTH-1];
            for (index = PIPELINE_DEPTH-1; index > 0; index = index - 1) begin
                pipeline_valid[index] = pipeline_valid[index-1];
                pipeline_data[index] = pipeline_data[index-1];
            end
            pipeline_valid[0] = 0;
            if (t_dav && issued < 256 &&
                (cycle < 80 || random_state[5:4] != 0)) begin
                pipeline_valid[0] = 1;
                pipeline_data[0] = issued[7:0];
                issued = issued + 1;
            end

            @(posedge clk);
            if (rst_n !== 1'b1)
                $fatal(1, "Unexpected primitive reset");

            // Sample BEFORE NBA updates: this is the response to the previous
            // edge's request, not this edge's r_ena. Check both asserted and
            // deasserted r_val so held-valid/duplicate responses cannot pass.
            if (r_val !== pending_response)
                $fatal(1, "Instance %0d cycle %0d: response latency/valid mismatch",
                       INSTANCE_ID, cycle);
            if (pending_response) begin
                if (r_dat !== pending_data || r_dat !== received[7:0])
                    $fatal(1, "Instance %0d byte %0d: expected %02x, got %02x",
                           INSTANCE_ID, received, pending_data, r_dat);
                received = received + 1;
                if (!r_ena)
                    responses_without_request = responses_without_request + 1;
            end
            if (t_dav !== (queued < 32))
                $fatal(1, "Instance %0d: advertisement did not reserve half capacity",
                       INSTANCE_ID);

            // Independent queue scoreboard. Read from the pre-edge queue,
            // including on simultaneous push/pop and on empty read+write.
            pop = r_ena && queued != 0;
            pending_response = pop;
            if (pop) begin
                pending_data = expected_queue[queue_head];
                queue_head = queue_head + 1;
                queued = queued - 1;
            end else if (r_ena) begin
                empty_requests = empty_requests + 1;
            end
            if (r_ena && previous_request)
                consecutive_requests = consecutive_requests + 1;
            previous_request = r_ena;
            if (t_ena) begin
                if (queued >= 64)
                    $fatal(1, "Instance %0d: in-flight writes overflowed queue", INSTANCE_ID);
                if (accepted >= 256 || t_dat !== accepted[7:0])
                    $fatal(1, "Simulation model write stream is not ordered");
                expected_queue[queue_tail] = t_dat;
                queue_tail = queue_tail + 1;
                accepted = accepted + 1;
                queued = queued + 1;
                if (pop)
                    simultaneous_push_pop = simultaneous_push_pop + 1;
                if (!t_dav)
                    writes_after_backpressure = writes_after_backpressure + 1;
            end
            if (queued > max_queued)
                max_queued = queued;
        end

        if (issued != 256 || accepted != 256 || received != 256 || queued != 0)
            $fatal(1, "Instance %0d: incomplete stream (%0d/%0d/%0d, queued %0d)",
                   INSTANCE_ID, issued, accepted, received, queued);
        if (responses_without_request == 0 || consecutive_requests == 0 ||
            simultaneous_push_pop == 0 || writes_after_backpressure == 0 ||
            empty_requests == 0 || max_queued <= 32 || max_queued > 64)
            $fatal(1, "Instance %0d: required protocol coverage missing", INSTANCE_ID);

        // A held response or extra echo after completion must also fail.
        repeat (4) begin
            @(negedge clk);
            r_ena = 1;
            t_ena = 0;
            @(posedge clk);
            if (r_val !== 1'b0)
                $fatal(1, "Instance %0d: duplicate response after stream", INSTANCE_ID);
        end
        $display("Instance %0d: bytes=%0d max_queue=%0d response_with_r_ena_low=%0d consecutive=%0d simultaneous=%0d in_flight_writes=%0d empty_requests=%0d",
                 INSTANCE_ID, received, max_queued, responses_without_request,
                 consecutive_requests, simultaneous_push_pop,
                 writes_after_backpressure, empty_requests);
        done = 1;
    end
endmodule
