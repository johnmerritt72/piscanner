// Free-running Super 8 sprocket for the scanner's take-up stall sensor.
//
// The film turns it one tooth per frame, so it stops when the film stops,
// unlike the take-up reel, which has a slip clutch. An AS5600 reads the
// magnet in its front face, as for the take-up spindle (see WIRING.md).
//
// Two printed parts: the body and a cap that holds the magnet. Assembly:
//   1. Push a button-head bolt (ISO 7380) into the body from the front, head
//      first, so the shank comes out through the hole in the back.
//   2. Glue the magnet into the cap, then glue the cap into the front of the
//      body. The bolt head is now trapped in a space slightly bigger than it,
//      so the sprocket can't come off, and the magnet sits on the axis.
//   3. Run a nut (and washer) up the shank to leave about 0.3 mm of end play,
//      then fix the bolt through the wood with a nut on the far side.
//   The sprocket spins on the bolt's unthreaded shank; the bolt never turns.
// Use a brass or A4 (316) stainless bolt: the head is right behind the
// magnet, and a steel one weakens its field.
//
// Units are mm. Print in resin (SLA/MSLA), because the teeth are about
// 0.5 mm; a filament printer's 0.4 mm nozzle can't make them cleanly.
// Settings are under Window > Customizer. Render (F6), then File > Export >
// STL, once with part = "body" and once with part = "cap" (or "both" for one
// file with the two side by side, which most print services accept).
//
// The film settings are from the user's film: Super 8 shrunk about 2.7%,
// measured on a 1200 dpi flatbed scan (47.24 pixels per mm). The teeth are
// narrow enough to fit film shrunk anywhere from 0 to about 3.5%.

/* [View] */
part = "both";            // [both, body, cap, assembled, section]

/* [Film] */
pitch = 4.121;            // Perforation pitch (10 perforations = 1947 px)
film_width = 7.77;        // 367 px
film_thickness = 0.14;
perf_near = 0.55;         // Film edge to the near side of a perforation (26 px)
perf_far = 1.44;          // Film edge to the far side (68 px)
perf_length = 1.08;       // Along the film (51 px)

/* [Sprocket] */
teeth = 10;               // The sprocket turns 360/teeth degrees per frame
perf_side = "back";       // [back, front] Which way the perforated edge faces: back (wood) or front (sensor)
guide_gap = 8.2;          // Between the flanges. Unshrunk Super 8 is 7.98 wide
flange_height = 1.0;      // Above the rim
flange_thickness = 0.8;
tooth_height = 0.55;      // Above the rim. The film is about 0.14 thick
tooth_length = 0.65;      // Along the film, at the base. The perforation is 1.08
tooth_width = 0.45;       // Across the film, at the base. The perforation is 0.89
far_support = 0.5;        // Rim under the unperforated edge, beyond the side clearance
relief_depth = 0.4;       // The picture area is recessed this far below the rim

/* [Bolt and magnet] */
bolt_diameter = 3.0;      // Shank diameter (M3)
bore_clearance = 0.2;     // Resin holes print slightly small: ream with a drill bit if tight
head_diameter = 5.7;      // M3 button head (ISO 7380)
head_height = 1.65;
head_clearance = 0.4;     // Around the head, and its end play inside the body
magnet_diameter = 6.0;
magnet_thickness = 2.5;
magnet_clearance = 0.15;
cap_floor = 0.6;          // Between the bolt head and the magnet
cap_ledge = 0.8;          // Width of the step the cap sits on
cap_fit = 0.1;            // Gap around the cap, for glue
boss_diameter = 5.0;      // Raised ring on the back face, so the nut's washer touches less
boss_height = 0.3;

$fn = 120;

// Derived sizes
pitch_r = teeth * pitch / (2 * PI);        // Where the film's centre line runs
rim_r = pitch_r - film_thickness / 2;      // Where the film's inner face rests
core_r = rim_r - relief_depth;
outer_r = rim_r + flange_height;
length = 2 * flange_thickness + guide_gap;
side_gap = (guide_gap - film_width) / 2;   // Each side, with the film centred
perf_centre = side_gap + (perf_near + perf_far) / 2;   // From the perforated side's flange
perf_band = side_gap + perf_far + 0.3;     // Rim width under the perforated edge
far_band = side_gap + far_support;         // Rim width under the other edge

magnet_depth = magnet_thickness + magnet_clearance;
cap_t = cap_floor + magnet_depth;
cavity_d = head_diameter + 2 * head_clearance;
cavity_h = head_height + head_clearance;
cap_d = cavity_d + 2 * cap_ledge;
bearing = length - cap_t - cavity_h;       // Length of the bore the shank turns in
bore_d = bolt_diameter + bore_clearance;

// Inner faces of the flanges, and where each part sits along the axis
back_face = flange_thickness;
front_face = flange_thickness + guide_gap;
perf_band_z = perf_side == "back" ? back_face : front_face - perf_band;
far_band_z = perf_side == "back" ? front_face - far_band : back_face;
tooth_z = perf_side == "back" ? back_face + perf_centre : front_face - perf_centre;

echo(str("Pitch diameter ", 2 * pitch_r, " mm, outside diameter ", 2 * outer_r,
         " mm, length ", length + boss_height, " mm, ", 360 / teeth, " degrees per frame"));
echo(str("Bore ", bore_d, " mm for ", bearing + boss_height, " mm; head space ", cavity_d,
         " x ", cavity_h, " mm; cap ", cap_d - 2 * cap_fit, " x ", cap_t, " mm"));
assert(bearing >= 3, "The shank's bore is under 3 mm long: use a lower bolt head or a longer sprocket");
assert(cap_d / 2 + 0.8 <= core_r, "The cap is too wide for the sprocket's core");

module tooth() {
    // Tapered with a rounded tip, standing on the rim and pointing outward
    // (+x). y runs along the film and z across it.
    hull() {
        translate([rim_r - 0.3, -tooth_length / 2, -tooth_width / 2])
            cube([0.3, tooth_length, tooth_width]);
        translate([rim_r + tooth_height - 0.15, 0, 0])
            resize([0.3, tooth_length * 0.5, tooth_width * 0.6]) sphere(r = 1, $fn = 24);
    }
}

module body() {
    difference() {
        union() {
            // Core, recessed under the picture area so only the edges touch
            cylinder(r = core_r, h = length);
            // Flanges
            cylinder(r = outer_r, h = flange_thickness);
            translate([0, 0, front_face]) cylinder(r = outer_r, h = flange_thickness);
            // Rims under the two edges of the film
            translate([0, 0, perf_band_z]) cylinder(r = rim_r, h = perf_band);
            translate([0, 0, far_band_z]) cylinder(r = rim_r, h = far_band);
            // Teeth, on the perforations' centre line
            for (i = [0 : teeth - 1])
                rotate([0, 0, i * 360 / teeth])
                    translate([0, 0, tooth_z]) tooth();
            // Boss on the back face
            translate([0, 0, -boss_height]) cylinder(d = boss_diameter, h = boss_height + 0.01);
        }
        // Bore for the shank, with a chamfer at each end
        translate([0, 0, -boss_height - 0.01]) cylinder(d = bore_d, h = length);
        translate([0, 0, -boss_height - 0.01]) cylinder(d1 = bore_d + 0.6, d2 = bore_d, h = 0.3);
        // Space for the bolt head
        translate([0, 0, bearing]) cylinder(d = cavity_d, h = cavity_h + 0.01);
        // Seat for the cap
        translate([0, 0, bearing + cavity_h]) cylinder(d = cap_d, h = cap_t + 0.01);
    }
}

module cap() {
    // Printed and shown magnet side up
    difference() {
        cylinder(d = cap_d - 2 * cap_fit, h = cap_t);
        translate([0, 0, cap_floor]) cylinder(d = magnet_diameter + magnet_clearance, h = magnet_depth + 0.01);
    }
}

module bolt() {
    // For the assembled and section views only
    color("gold") {
        translate([0, 0, bearing + head_clearance / 2]) cylinder(d = head_diameter, h = head_height);
        translate([0, 0, -12]) cylinder(d = bolt_diameter, h = 12 + bearing + head_clearance / 2);
    }
}

module assembled() {
    body();
    color("lightblue") translate([0, 0, length - cap_t]) cap();
    color("silver") translate([0, 0, length - magnet_depth + 0.05]) cylinder(d = magnet_diameter, h = magnet_thickness);
    bolt();
}

if (part == "body") body();
else if (part == "cap") cap();
else if (part == "both") { body(); translate([2 * outer_r + 4, 0, 0]) cap(); }
else if (part == "assembled") assembled();
else if (part == "section") difference() { assembled(); translate([0, -50, -50]) cube(100); }
