-- The association's real name, address and contact, as printed on its own statement (office, 2026-11-30).
-- Only fills in what nobody typed yet: a name, address or contact the office saved itself is left alone.
UPDATE settings SET value = '"Vista Verde North Executive Village Homeowners Association, Inc."'
 WHERE key = 'association_name' AND value IN ('""', '"Vista Verde Homeowners Association"', '"Vista Verde HOA"');
UPDATE settings SET value = '"V. V. Ave. Corner Brasilia St., Llano, Caloocan City"' WHERE key = 'association_address' AND value = '""';
UPDATE settings SET value = '"VVNEVHAI Office: 8-251-76-25 / Email: vvnevhai@gmail.com"' WHERE key = 'association_contact' AND value = '""';
