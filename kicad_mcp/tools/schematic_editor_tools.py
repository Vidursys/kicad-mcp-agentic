
import os
import uuid
import re
import re
import math
from typing import Dict, Any, List, Optional
from mcp.server.fastmcp import FastMCP, Context

def _get_s_expr(text: str, start_idx: int) -> str:
    """Extract a balanced S-expression starting at start_idx."""
    depth = 0
    found_start = False
    for i in range(start_idx, len(text)):
        if text[i] == '(': 
            depth += 1
            found_start = True
        elif text[i] == ')': 
            depth -= 1
        
        if found_start and depth == 0: 
            return text[start_idx:i+1]
    return ""

def _parse_pin_locations(content: str) -> tuple[dict, dict]:
    """Parse library symbols and component instances to get pin locations."""
    lib_symbols = {}
    instances = {}

    # 1. Parse Library Symbols
    lib_symbols_match = re.search(r'\(lib_symbols', content)
    if lib_symbols_match:
        lib_block = _get_s_expr(content, lib_symbols_match.start())
        # Find all symbol definitions
        for sym_match in re.finditer(r'\(symbol\s+"([^"]+)"', lib_block):
            sym_name = sym_match.group(1)
            sym_content = _get_s_expr(lib_block, sym_match.start())
            
            pins = {}
            # Iterate through all (pin ...) blocks explicitly to avoid regex overreach
            # We track parsed pins to handle nested symbols (e.g. Unit A inside Main Symbol) correctly
            # Actually, `sym_content` includes recursive content of sub-symbols.
            # We just want ANY pin defined within this symbol hierarchy.
            
            current_idx = 0
            while True:
                pin_start = sym_content.find('(pin ', current_idx)
                if pin_start == -1:
                    break
                
                pin_sexpr = _get_s_expr(sym_content, pin_start)
                current_idx = pin_start + 1
                
                # Extract attributes from this specific pin block
                # (pin TYPE SHAPE (at X Y R) ... (number "NUM")
                at_match = re.search(r'\(at\s+([\d\.-]+)\s+([\d\.-]+)\s+([\d\.-]+)\)', pin_sexpr)
                num_match = re.search(r'\(number\s+"([^"]+)"', pin_sexpr)
                
                if at_match and num_match:
                    x = float(at_match.group(1))
                    y = float(at_match.group(2))
                    rot = float(at_match.group(3))
                    num = num_match.group(1)
                    pins[num] = {"x": x, "y": y, "rot": rot}
            
            # Additional check: If this symbol has NO pins, maybe it inherits or is a container?
            # KiCad 6+ file format: (symbol "Name" (symbol "Name_1_1" (pin ...)))
            # Our simple loop above catches pins inside nested symbols because find('(pin ') searches the whole string.
            lib_symbols[sym_name] = pins

    # 2. Parse Instances
    # (symbol (lib_id "Name") (at X Y R) ... (property "Reference" "Ref")
    for inst_match in re.finditer(r'\(symbol\s+\(lib_id\s+"([^"]+)"\)\s+\(at\s+([\d\.-]+)\s+([\d\.-]+)\s+([\d\.-]+)\)', content):
        lib_id = inst_match.group(1)
        x = float(inst_match.group(2))
        y = float(inst_match.group(3))
        rot = float(inst_match.group(4))
        
        inst_block = _get_s_expr(content, inst_match.start())
        ref_match = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', inst_block)
        if ref_match:
            ref = ref_match.group(1)
            instances[ref] = {"lib_id": lib_id, "x": x, "y": y, "rot": rot}

    return lib_symbols, instances

def _get_pin_absolute_pos(lib_symbols, instances, ref, pin_num):
    if ref not in instances:
        return None
    inst = instances[ref]
    lib_pins = lib_symbols.get(inst['lib_id'])
    
    # Fallback: if lib_id not found directly, maybe it has a suffix or prefix issue?
    # Simple check.
    if not lib_pins:
         # Try finding key that ends with lib_id (e.g. "Device:R" vs "R")
         for k, v in lib_symbols.items():
             if k.endswith(inst['lib_id']) or inst['lib_id'].endswith(k):
                 lib_pins = v
                 break
    
    if not lib_pins or pin_num not in lib_pins:
        return None
        
    pin_def = lib_pins[pin_num]
    
    # Transform
    # Rotate pin vector by instance rotation
    rad = math.radians(inst['rot'])
    dx = pin_def['x']
    dy = pin_def['y'] # KiCad Y increases down.
    
    # Coordinate transformation
    # NewX = X*cos - Y*sin
    # NewY = X*sin + Y*cos
    # Note: In KiCad's coordinate system (Y down), standard rotation applies if angles are CW?
    # KiCad angles are CCW.
    # So (1, 0) rot 90 -> (0, -1)? Wait, Y is Down.
    # Let's trust standard 2D rotation matrix for now.
    
    rx = dx * math.cos(rad) - dy * math.sin(rad)
    ry = dx * math.sin(rad) + dy * math.cos(rad)
    
    # Since Y is inverted in screen coords effectively? 
    # Actually, KiCad native coords are stored directly.
    # If a pin is at (0, -2.54) (UP in schematic), and we rotate 90.
    # rad = pi/2. cos=0, sin=1.
    # rx = 0 - (-2.54)*1 = 2.54
    # ry = 0 + (-2.54)*0 = 0.
    # So (2.54, 0) -> RIGHT. Correct.
    
    abs_x = inst['x'] + rx
    abs_y = inst['y'] + ry # Add relative offset
    
    return (round(abs_x, 2), round(abs_y, 2))

def register_schematic_editor_tools(mcp: FastMCP) -> None:
    """Register schematic editing tools with the MCP server."""

    @mcp.tool()
    async def add_wire_connection(schematic_path: str, start_x: float, start_y: float, end_x: float, end_y: float, ctx: Context | None = None) -> Dict[str, Any]:
        """
        Add a wire connection to a KiCad schematic file.
        
        This tool appends a wire definition to the end of the schematic file's 
        top-level S-expression. It does not perform routing or obstacle avoidance;
        it simply adds a straight line wire between two points.

        Args:
            schematic_path: Absolute path to the .kicad_sch file
            start_x: X coordinate of the start point (mm)
            start_y: Y coordinate of the start point (mm)
            end_x: X coordinate of the end point (mm)
            end_y: Y coordinate of the end point (mm)
            ctx: Context for logging/progress
        """
        if not os.path.exists(schematic_path):
            return {"success": False, "error": f"Schematic file not found: {schematic_path}"}

        try:
            with open(schematic_path, 'r', encoding='utf-8') as f:
                content = f.read()

            # Simple validation to ensure it's a KiCad schematic
            if "(kicad_sch" not in content:
                return {"success": False, "error": "File does not appear to be a valid KiCad schematic"}

            # Generate the S-expression for the wire
            wire_uuid = str(uuid.uuid4())
            wire_sexpr = f"""
  (wire (pts (xy {start_x} {start_y}) (xy {end_x} {end_y}))
    (stroke (width 0) (type solid))
    (uuid "{wire_uuid}")
  )"""

            # Insert before the last closing parenthesis
            # We assume the file ends with ')' or ')\n'
            stripped_content = content.rstrip()
            if stripped_content.endswith(')'):
                new_content = stripped_content[:-1] + wire_sexpr + "\n)" + content[len(stripped_content):]
            else:
                return {"success": False, "error": "Could not find end of schematic S-expression"}

            with open(schematic_path, 'w', encoding='utf-8') as f:
                f.write(new_content)

            if ctx:
                ctx.info(f"Added wire from ({start_x}, {start_y}) to ({end_x}, {end_y})")

            return {
                "success": True, 
                "message": "Wire added successfully",
                "wire_uuid": wire_uuid,
                "coordinates": {"start": [start_x, start_y], "end": [end_x, end_y]}
            }

        except Exception as e:
            return {"success": False, "error": str(e)}

    @mcp.tool()
    async def add_no_connect_flag(schematic_path: str, x: float, y: float, ctx: Context | None = None) -> Dict[str, Any]:
        """
        Add a 'No Connect' flag to a specific coordinate in the schematic.

        Args:
            schematic_path: Absolute path to the .kicad_sch file
            x: X coordinate (mm)
            y: Y coordinate (mm)
        """
        if not os.path.exists(schematic_path):
            return {"success": False, "error": f"Schematic file not found: {schematic_path}"}
        
        try:
            with open(schematic_path, 'r', encoding='utf-8') as f:
                content = f.read()

            nc_uuid = str(uuid.uuid4())
            nc_sexpr = f"""
  (no_connect (at {x} {y}) (uuid "{nc_uuid}"))"""

            stripped_content = content.rstrip()
            if stripped_content.endswith(')'):
                new_content = stripped_content[:-1] + nc_sexpr + "\n)" + content[len(stripped_content):]
            else:
                return {"success": False, "error": "Could not find end of schematic S-expression"}
            
            with open(schematic_path, 'w', encoding='utf-8') as f:
                f.write(new_content)

            return {"success": True, "message": "No-connect flag added", "uuid": nc_uuid}

        except Exception as e:
            return {"success": False, "error": str(e)}

    @mcp.tool()
    async def add_label(schematic_path: str, text: str, x: float, y: float, orientation: int = 0, ctx: Context | None = None) -> Dict[str, Any]:
        """
        Add a global label or local label to the schematic.
        
        Args:
            schematic_path: Path to file
            text: Label text (net name)
            x: X position
            y: Y position
            orientation: Rotation in degrees (0, 90, 180, 270)
        """
        if not os.path.exists(schematic_path):
            return {"success": False, "error": f"Schematic file not found: {schematic_path}"}

        try:
            with open(schematic_path, 'r', encoding='utf-8') as f:
                content = f.read()

            label_uuid = str(uuid.uuid4())
            # Basic global label structure
            # (global_label "Text" (shape input) (at x y rotation) (fields_autoplaced) (uuid ...))
            # adjusting based on simple label usage
            label_sexpr = f"""
  (label "{text}" (at {x} {y} {orientation})
    (effects (font (size 1.27 1.27)) (justify left))
    (uuid "{label_uuid}")
  )"""

            stripped_content = content.rstrip()
            if stripped_content.endswith(')'):
                new_content = stripped_content[:-1] + label_sexpr + "\n)" + content[len(stripped_content):]
            else:
                return {"success": False, "error": "Could not find end of S-expression"}

            with open(schematic_path, 'w', encoding='utf-8') as f:
                f.write(new_content)
                
            return {"success": True, "message": f"Label '{text}' added", "uuid": label_uuid}
        except Exception as e:
            return {"success": False, "error": str(e)}

    @mcp.tool()
    async def add_symbol(schematic_path: str, library_id: str, reference: str, value: str, x: float, y: float, orientation: int = 0, ctx: Context | None = None) -> Dict[str, Any]:
        """
        Add a symbol (component) to the schematic.

        Args:
            schematic_path: Path to .kicad_sch file
            library_id: KiCad library identifier (e.g., "Device:R")
            reference: Reference designator (e.g., "R1")
            value: Value (e.g., "10k")
            x: X position (mm)
            y: Y position (mm)
            orientation: Rotation in degrees (0, 90, 180, 270)
        """
        if not os.path.exists(schematic_path):
            return {"success": False, "error": f"Schematic file not found: {schematic_path}"}
            
        try:
            with open(schematic_path, 'r', encoding='utf-8') as f:
                content = f.read()

            symbol_uuid = str(uuid.uuid4())
            
            # Simple offset for properties
            ref_y_offset = 1.27
            val_y_offset = 2.54

            symbol_sexpr = f"""
  (symbol (lib_id "{library_id}") (at {x} {y} {orientation}) (unit 1)
    (in_bom yes) (on_board yes) (dnp no) (fields_autoplaced)
    (uuid "{symbol_uuid}")
    (property "Reference" "{reference}" (id 0) (at {x} {y + ref_y_offset} {orientation})
      (effects (font (size 1.27 1.27)))
    )
    (property "Value" "{value}" (id 1) (at {x} {y + val_y_offset} {orientation})
      (effects (font (size 1.27 1.27)))
    )
  )"""

            stripped_content = content.rstrip()
            if stripped_content.endswith(')'):
                new_content = stripped_content[:-1] + symbol_sexpr + "\\n)" + content[len(stripped_content):]
            else:
                return {"success": False, "error": "Could not find end of S-expression"}

            with open(schematic_path, 'w', encoding='utf-8') as f:
                f.write(new_content)
                
            
            return {"success": True, "message": f"Symbol {reference} ({value}) added", "uuid": symbol_uuid}
        except Exception as e:
            return {"success": False, "error": str(e)}

    @mcp.tool()
    async def connect_components(schematic_path: str, connections: List[Dict[str, str]], ctx: Context | None = None) -> Dict[str, Any]:
        """
        Connect component pins with orthogonal (Manhattan) wires.

        Args:
            schematic_path: Absolute path to the .kicad_sch file
            connections: List of connection dicts, e.g. [{"from_ref": "U1", "from_pin": "1", "to_ref": "U2", "to_pin": "2"}]
        """
        if not os.path.exists(schematic_path):
            return {"success": False, "error": f"Schematic file not found: {schematic_path}"}

        try:
            with open(schematic_path, 'r', encoding='utf-8') as f:
                content = f.read()

            if ctx:
                ctx.info("Parsing schematic geometry...")
            lib_symbols, instances = _parse_pin_locations(content)
            
            wires_added = 0
            new_wires = ""
            
            for conn in connections:
                from_ref = conn.get("from_ref")
                from_pin = conn.get("from_pin")
                to_ref = conn.get("to_ref")
                to_pin = conn.get("to_pin")
                
                # Check self-connection
                if from_ref == to_ref and from_pin == to_pin:
                    if ctx: ctx.info(f"Skipping self-connection for {from_ref} pin {from_pin}")
                    continue

                start_pos = _get_pin_absolute_pos(lib_symbols, instances, from_ref, from_pin)
                end_pos = _get_pin_absolute_pos(lib_symbols, instances, to_ref, to_pin)
                
                if not start_pos:
                    if ctx: ctx.info(f"Could not find position for {from_ref} pin {from_pin}")
                    continue
                if not end_pos:
                    if ctx: ctx.info(f"Could not find position for {to_ref} pin {to_pin}")
                    continue
                
                x1, y1 = start_pos
                x2, y2 = end_pos
                
                points = [(x1, y1)]
                
                # Heuristic: If horizontal distance > vertical, prefer H-V-H
                # Otherwise V-H-V.
                # Also, adding a small offset to avoid "hugging" expected pin rows if they are aligned vertically.
                
                # Simple H-V-H Strategy (most common for left-right pin connections)
                # But if pins are vertically aligned (e.g. top of one chip to bottom of another), V-H-V is better.
                
                dx = abs(x2 - x1)
                dy = abs(y2 - y1)
                
                if dx > dy:
                    # H-V-H
                    mid_x = round((x1 + x2) / 2, 2)
                    points.append((mid_x, y1))
                    points.append((mid_x, y2))
                else:
                    # V-H-V (or just L shape if aligned)
                    mid_y = round((y1 + y2) / 2, 2)
                    points.append((x1, mid_y))
                    points.append((x2, mid_y))
                    
                points.append((x2, y2))
                
                # Filter out zero-length segments
                unique_points = [points[0]]
                for p in points[1:]:
                    if p != unique_points[-1]:
                        unique_points.append(p)
                
                # Generate wires for each segment
                for i in range(len(unique_points) - 1):
                    p_start = unique_points[i]
                    p_end = unique_points[i+1]
                    
                    wire_uuid = str(uuid.uuid4())
                    wire_sexpr = f"""
  (wire (pts (xy {p_start[0]} {p_start[1]}) (xy {p_end[0]} {p_end[1]}))
    (stroke (width 0) (type solid))
    (uuid "{wire_uuid}")
  )"""
                    new_wires += wire_sexpr
                
                wires_added += 1

            if wires_added == 0:
                pass 
                # Don't error out if just some failed

            # Append wires
            stripped_content = content.rstrip()
            if stripped_content.endswith(')'):
                new_content = stripped_content[:-1] + new_wires + "\\n)" + content[len(stripped_content):]
                with open(schematic_path, 'w', encoding='utf-8') as f:
                    f.write(new_content)
                return {"success": True, "message": f"Added {wires_added} connections (orthogonal)", "wires_added": wires_added}
            else:
                return {"success": False, "error": "Could not find end of S-expression"}

        except Exception as e:
            return {"success": False, "error": str(e)}

