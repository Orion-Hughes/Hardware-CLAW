import unittest

from hardware_claw.catalog import KnowledgeCatalog
from hardware_claw.validation.power import supply_issues


class ContactNets(unittest.TestCase):
    def setUp(self):
        c = KnowledgeCatalog()
        self.hw = {'mcu': c.get('esp32_s3_devkitc1_n32r16v'),
                   'switch': c.get('pushbutton_12mm')}

    def codes(self, *pairs):
        return {code for code, _ in supply_issues(self.hw, pairs)}

    def test_either_alias_in_each_contact(self):
        for signal in ('1.l', '1.r'):
            for ground in ('2.l', '2.r'):
                self.assertEqual(self.codes(('mcu:7', 'switch:'+signal),
                                            ('switch:'+ground, 'mcu:GND.3')), set())
                self.assertEqual(self.codes(('mcu:7', 'switch:'+ground),
                                            ('switch:'+signal, 'mcu:GND.3')), set())
        self.assertIn('CONTACT_NO_GPIO', self.codes(('mcu:GND.3','switch:2.l')))

    def test_permanent_clamp_and_activated_short(self):
        common = [('mcu:4','switch:1.r'), ('mcu:GND.2','switch:2.l')]
        self.assertIn('CONTACT_RAIL_SHORT', self.codes(*common, ('switch:1.l','mcu:3V3.1')))
        codes = self.codes(*common, ('switch:1.l','mcu:GND.1'))
        self.assertTrue({'CONTACT_GPIO_CLAMPED', 'CONTACT_BYPASSED'} <= codes)

    def test_multi_instance_independent_and_bridged_aliases(self):
        self.hw['other'] = self.hw['switch']
        pairs = [('mcu:4','switch:1.r'), ('mcu:7','other:1.l'),
                 ('mcu:GND.1','other:2.r'), ('other:2.l','switch:2.r')]
        self.assertFalse(self.codes(*pairs))
        self.assertIn('CONTACT_GPIO_CLAMPED', self.codes(*pairs, ('other:1.r','switch:2.l')))
