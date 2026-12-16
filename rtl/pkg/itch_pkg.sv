package itch_pkg;

  // This package holds constants shared by several blocks; no single block uses all of them.
  // verilator lint_off UNUSEDPARAM

  // Field and bus widths in BITS.
  // Sizes in docs/itch_field_map.md are in BYTES: multiply by 8.
  localparam int unsigned LOCATE_W     = 16;  // stock locate, 2 bytes
  localparam int unsigned TS_W         = 48;  // timestamp, 6 bytes
  localparam int unsigned ORDER_REF_W  = 64;  // order reference, 8 bytes
  localparam int unsigned SHARE_W      = 32;  // shares, 4 bytes
  localparam int unsigned PRICE_W      = 32;  // price, 4 bytes (4 implied decimals)
  localparam int unsigned AXIS_DATA_W  = 64;  // AXI-Stream data bus
  localparam int unsigned AXIS_KEEP_W  = AXIS_DATA_W / 8;  // one keep bit per byte


    // Expected message length in BYTES (docs/itch_field_map.md).
  localparam int unsigned LEN_SYS_EVENT = 12;  // S
  localparam int unsigned LEN_STOCK_DIR = 39;  // R
  localparam int unsigned LEN_ORDER_ADD = 36;  // A
  localparam int unsigned LEN_ADD_MPID  = 40;  // F
  localparam int unsigned LEN_EXEC      = 31;  // E
  localparam int unsigned LEN_EXEC_PX   = 36;  // C
  localparam int unsigned LEN_CANCEL    = 23;  // X
  localparam int unsigned LEN_DELETE    = 19;  // D
  localparam int unsigned LEN_REPLACE   = 35;  // U

  // Largest message and the number of bus beats it needs.
  localparam int unsigned MAX_MSG_LEN = 40;    // F
  localparam int unsigned MAX_BEATS   = (MAX_MSG_LEN + AXIS_KEEP_W - 1) / AXIS_KEEP_W;  // 5

  // Order table sizing: 2^ORDER_SETS_LOG2 sets of ORDER_WAYS ways (32K orders at 11 and 16).
  localparam int unsigned ORDER_SETS_LOG2 = 11;
  // Ways per set, and the set index: 0 = low bits of the order reference, 1 = hash
  // (docs/design_order_book.md section 4.1).
  localparam int unsigned ORDER_WAYS      = 16;
  localparam int unsigned ORDER_HASHED    = 1;

  // Price levels: a fixed window of 2^PRICE_WINDOW_LOG2 ticks per side. One tick is
  // PRICE_TICK price units (100 = $0.01, since prices carry 4 implied decimals).
  localparam int unsigned PRICE_WINDOW_LOG2 = 10;
  localparam int unsigned PRICE_TICK        = 100;

  // Stocks on the watchlist of the order book (docs/design_order_book.md).
  localparam int unsigned BOOK_SYMBOLS = 16;


typedef enum logic[7:0] {
    MSG_SYS_EVENT = "S",
    MSG_STOCK_DIR = "R",
    MSG_ORDER_ADD = "A",
    MSG_ADD_MPID = "F",
    MSG_EXEC = "E",
    MSG_EXEC_PX = "C",
    MSG_CANCEL = "X",
    MSG_DELETE = "D",
    MSG_REPLACE = "U"
} msg_type_e;


typedef enum logic{
    SIDE_SELL=1'b0,
    SIDE_BUY=1'b1
} side_e;

// Operations the order book controller requests from order_table.
typedef enum logic [1:0] {
    ORD_LOOKUP = 2'd0,   // find the order
    ORD_INSERT = 2'd1,   // add an order
    ORD_DELETE = 2'd2,   // remove an order
    ORD_REDUCE = 2'd3    // subtract shares; removed when it reaches 0
} order_op_e;

// Operations the order book controller requests from price_levels.
typedef enum logic {
    LVL_ADD = 1'b0,      // add shares at a price
    LVL_SUB = 1'b1      // remove shares at a price
} lvl_op_e;


typedef struct packed {
    msg_type_e msg_type; // 8bits
    logic[LOCATE_W-1:0] stock_locate; // 16bits
    logic [TS_W-1:0] timestamp; // 48bits
    logic [ORDER_REF_W-1:0] order_ref; // 64bits
    logic [ORDER_REF_W-1:0] new_order_ref; // 64bits
    side_e side; // 1bit
    logic [SHARE_W-1:0] shares; // 32bits
    logic [PRICE_W-1:0] price; // 32bits

} itch_msg_t;

typedef struct packed {
    logic [LOCATE_W-1:0] stock_locate; // 16bits
    logic [PRICE_W-1:0] bid_px; // 32bits
    logic [SHARE_W-1:0] bid_qty; // 32bits
    logic [PRICE_W-1:0] ask_px; // 32bits
    logic [SHARE_W-1:0] ask_qty; // 32bits
    logic bid_valid; // 1bit
    logic ask_valid; // 1bit

} bbo_t;

  // Expected length in bytes for a message type byte; 0 for unsupported types.
  function automatic int unsigned msg_len(input logic [7:0] t);
    case (t)
      MSG_SYS_EVENT: return LEN_SYS_EVENT;
      MSG_STOCK_DIR: return LEN_STOCK_DIR;
      MSG_ORDER_ADD: return LEN_ORDER_ADD;
      MSG_ADD_MPID:  return LEN_ADD_MPID;
      MSG_EXEC:      return LEN_EXEC;
      MSG_EXEC_PX:   return LEN_EXEC_PX;
      MSG_CANCEL:    return LEN_CANCEL;
      MSG_DELETE:    return LEN_DELETE;
      MSG_REPLACE:   return LEN_REPLACE;
      default:       return 0;
    endcase
  endfunction
  



endpackage
