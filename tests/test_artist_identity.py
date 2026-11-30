import unittest
from urllib.parse import parse_qs, urlsplit

from hyphy_curator.artist_identity import itunes_artist_evidence, opening_artist_evidence, suggest_artist_name
from hyphy_curator.musicbrainz import MusicBrainzDeferred, MusicBrainzPacer


FIRST = '12345678-1234-1234-1234-123456789abc'
SECOND = '12345678-1234-1234-1234-123456789def'


class ArtistIdentityTests(unittest.TestCase):
    def lookup(self,name,rows):
        seen=[]
        result=suggest_artist_name(name,pacer=MusicBrainzPacer(),
                                   fetch=lambda url:(seen.append(url) or {'artists':rows}))
        self.assertEqual(len(seen),1)
        return result,parse_qs(urlsplit(seen[0]).query)

    def test_independent_source_supplies_unique_narrow_variant(self):
        result, query=self.lookup('Forest Frank',[{'id':FIRST,'name':'Forrest Frank'}])
        self.assertEqual((result.name,result.artist_id,result.source,result.basis),
                         ('Forrest Frank',FIRST,'musicbrainz','repeated-letter'))
        self.assertEqual(query['limit'],['12'])
        self.assertIn('artist:forest~1',query['query'][0])

    def test_exact_literal_wins_and_equal_canonical_identities_are_ambiguous(self):
        for other in ('Forest Frank','Forrest Frank'):
            with self.subTest(other=other):
                value,_=self.lookup('Forest Frank',[{'id':FIRST,'name':'Forrest Frank'},
                                                    {'id':SECOND,'name':other}])
                self.assertIsNone(value)

    def test_exact_source_alias_does_not_require_spelling_similarity(self):
        value,_=self.lookup('The Stage Name',[{'id':FIRST,'name':'Original Artist',
                                              'aliases':[{'name':'The Stage Name'}]}])
        self.assertEqual(value.basis,'source-alias')

    def test_no_collapse_of_words_transpositions_or_unrelated_returns(self):
        for typed, returned in (('A B','AB'),('Forest Frank','Frank Forrest'),('Forest Frank','Florist Frank')):
            with self.subTest(typed=typed,returned=returned):
                value,_=self.lookup(typed,[{'id':FIRST,'name':returned}])
                self.assertIsNone(value)

    def test_provider_backoff_is_not_a_false_artist_match(self):
        gate=MusicBrainzPacer(clock=lambda:0)
        gate.fetch(lambda _:None,'fixture')
        with self.assertRaises(MusicBrainzDeferred):
            suggest_artist_name('Forest Frank',fetch=lambda _:self.fail('Paced lookup must not issue HTTP'),pacer=gate)

    def test_truncated_artist_page_cannot_claim_uniqueness(self):
        value=suggest_artist_name('Forest Frank',pacer=MusicBrainzPacer(),
                                  fetch=lambda _:{'artists':[{'id':FIRST,'name':'Forrest Frank'}],'count':16})
        self.assertIsNone(value)

    @staticmethod
    def apple_song(track_id, artist_id, artist='Forrest Frank'):
        return {'kind':'song','artistName':artist,'artistId':artist_id,'trackId':track_id,
                'trackViewUrl':f'https://music.apple.com/us/song/{track_id}'}

    def test_apple_backup_requires_distinct_recordings_with_one_exact_artist_id(self):
        rows=[self.apple_song(12,1),self.apple_song(13,1),self.apple_song(4,2,'Other Artist')]
        proof=itunes_artist_evidence('Forest Frank',fetch=lambda _:{'results':rows})
        self.assertEqual((proof.name,proof.artist_id,proof.basis),('Forrest Frank','1','recording-backed-repeat'))
        self.assertEqual([lead[0] for lead in proof.recording_leads],[('itunes-store','12'),('itunes-store','13')])
        for ambiguous in ([self.apple_song(14,3)], [self.apple_song(14,3,'Forest Frank')]):
            with self.subTest(ambiguous=ambiguous):
                self.assertIsNone(itunes_artist_evidence('Forest Frank',fetch=lambda _:{'results':rows+ambiguous}))
        self.assertIsNone(itunes_artist_evidence('Forest Frank',fetch=lambda _:{'results':rows[:1]}))

    def test_backup_only_follows_unavailable_primary_and_cannot_override_no_match(self):
        calls=[]
        def backup(name):
            calls.append(name)
            return 'fixture'
        def unavailable(name):
            raise MusicBrainzDeferred(90,503)
        self.assertIsNone(opening_artist_evidence('Forest Frank',primary=lambda _:None,backup=backup))
        self.assertEqual(opening_artist_evidence('Forest Frank',primary=unavailable,backup=backup),'fixture')
        self.assertEqual(calls,['Forest Frank'])


if __name__=='__main__':
    unittest.main()
