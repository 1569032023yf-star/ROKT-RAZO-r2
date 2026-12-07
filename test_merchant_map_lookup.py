"""Offline Maps identity regression tests. No browser/network/business DB."""
from copy import deepcopy
from unittest.mock import patch,MagicMock
import unittest

from merchant_map_lookup import match_map_candidates,resolve_map_website


class MerchantMapLookupTests(unittest.TestCase):
    subject={'business_name':'PAPER BOAT BOOKSELLERS LLC','city':'Seattle','state':'WA',
             'formatted_address':'6040 CALIFORNIA AVE SW, SEATTLE, WA 98136','phone':'2067438283'}

    def row(self,**changes):
        value={'provider_result_id':'observed-map-1','business_name':'Paper Boat Booksellers',
            'formatted_address':'6040 California Avenue Southwest, Seattle, WA 98136','city':'Seattle','state':'WA',
            'phone':'(206) 743-8283','website':'https://paperboatbooksellers.test/',
            'source_url':'https://www.google.com/maps/place/Paper+Boat+Booksellers/data=!1s0x123:0x456',
            'fetched_at':'2026-12-01T00:00:00Z','raw_payload':{'detail_status':'ok','authority_url':'https://paperboatbooksellers.test/'}}
        value.update(changes);return value

    def test_exact_address_and_name_returns_observed_authority(self):
        result=match_map_candidates(self.subject,[self.row()])
        self.assertEqual(result['state'],'resolved')
        self.assertEqual(result['hints'],['https://paperboatbooksellers.test/'])
        self.assertIn('street',result['evidence'][0]['matched_fields'])
        self.assertTrue(result['evidence'][0]['phone_matched'])

    def test_house_number_conflict_cannot_be_overridden_by_headquarters_phone(self):
        result=match_map_candidates(self.subject,[self.row(formatted_address='6042 California Ave SW, Seattle, WA 98136')])
        self.assertFalse(result['hints'])
        self.assertEqual(result['candidates'][0]['reason'],'house_number_conflict')

    def test_street_direction_conflict_cannot_be_overridden_by_phone(self):
        result=match_map_candidates(self.subject,[self.row(formatted_address='6040 California Ave NW, Seattle, WA 98136')])
        self.assertFalse(result['hints'])
        self.assertEqual(result['candidates'][0]['reason'],'street_or_direction_conflict')

    def test_correct_branch_wins_over_same_brand_other_house(self):
        other=self.row(provider_result_id='other',formatted_address='1100 California Ave SW, Seattle, WA 98136')
        result=match_map_candidates(self.subject,[other,self.row()])
        self.assertEqual(result['state'],'resolved')

    def test_source_unit_and_street_aliases_do_not_create_false_conflict(self):
        source={**self.subject,'formatted_address':'6040 CALIFORNIA AVE SW #2B, SEATTLE, WA 98136'}
        result=match_map_candidates(source,[self.row()])
        self.assertEqual(result['state'],'resolved')

    def test_two_plausible_branches_without_source_address_remain_ambiguous(self):
        source={**self.subject,'formatted_address':''}
        second=self.row(provider_result_id='branch2',formatted_address='1100 California Ave SW, Seattle, WA 98136')
        result=match_map_candidates(source,[self.row(),second])
        self.assertEqual(result['state'],'identity_review')
        self.assertFalse(result['hints'])

    def test_one_phone_match_without_source_address_is_explicitly_limited(self):
        result=match_map_candidates({**self.subject,'formatted_address':''},[self.row()])
        self.assertEqual(result['state'],'resolved')
        self.assertNotIn('street',result['evidence'][0]['matched_fields'])

    def test_query_city_is_not_substituted_for_actual_address(self):
        result=match_map_candidates(self.subject,[self.row(formatted_address='6040 California Ave SW, Bellevue, WA 98004')])
        self.assertFalse(result['hints'])
        self.assertEqual(result['candidates'][0]['reason'],'city_or_state_unconfirmed_or_mismatched')

    def test_similar_generic_bookstore_name_is_not_identity(self):
        result=match_map_candidates(self.subject,[self.row(business_name='Paper Lantern Bookstore')])
        self.assertFalse(result['hints'])

    def test_social_authority_or_unconfirmed_detail_is_not_a_website_hint(self):
        social=self.row(website='https://facebook.com/shop',raw_payload={'detail_status':'ok','authority_url':'https://facebook.com/shop'})
        result=match_map_candidates(self.subject,[social])
        self.assertFalse(result['hints'])
        bad=self.row(raw_payload={'detail_status':'network_error','authority_url':'https://paperboatbooksellers.test/'})
        self.assertFalse(match_map_candidates(self.subject,[bad])['hints'])

    def test_duplicate_real_place_does_not_create_fake_ambiguity(self):
        row=self.row();self.assertEqual(match_map_candidates(self.subject,[row,deepcopy(row)])['state'],'resolved')

    def test_access_block_stops_hints_even_when_prior_rows_exist(self):
        run={'status':'access_blocked','results':[self.row()],'errors':[{'error':'VERIFICATION_REQUIRED'}],'evidence_file':'cache-fixture.json','queries':[]}
        with patch('merchant_map_lookup.MapsDiscovery') as source:
            source.return_value.collect_city.return_value=run
            result=resolve_map_website(self.subject,'offline-cache-fixture',60)
        self.assertEqual(result['state'],'access_blocked');self.assertFalse(result['hints'])

    def test_wrapper_reuses_existing_adapter_with_bounded_exact_name_query(self):
        run={'status':'partial','results':[self.row()],'errors':[],'evidence_file':'cache-fixture.json','queries':[]}
        with patch('merchant_map_lookup.MapsDiscovery') as source:
            source.return_value.collect_city.return_value=run
            result=resolve_map_website(self.subject,'offline-cache-fixture',60)
        self.assertEqual(result['state'],'resolved')
        self.assertEqual(source.call_args.kwargs['max_results'],3)
        self.assertEqual(source.call_args.kwargs['max_scrolls'],3)
        self.assertEqual(source.call_args.kwargs['budget_seconds']+25,60)
        self.assertEqual(source.return_value.collect_city.call_args.kwargs['families'],('PAPER BOAT BOOKSELLERS',))
        self.assertEqual(result['cache_file'],'cache-fixture.json')

    def test_insufficient_remaining_budget_does_not_start_unsupervised_extra_work(self):
        with patch('merchant_map_lookup.MapsDiscovery') as source:
            result=resolve_map_website(self.subject,'offline-cache-fixture',20)
        source.assert_not_called();self.assertEqual(result['state'],'budget_exhausted')


if __name__=='__main__':unittest.main()
