import os
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch

# Ensure workspace root is importable
ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config import Config
from database import mongodb_setup
from server import NewsToInstagramPipeline


def _make_response(status_code=200, json_data=None, text=''):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError('No JSON')
    return resp


class TestReelsUploadReliability(unittest.TestCase):
    def setUp(self):
        with patch('server.BackInstaDB'), \
             patch('pymongo.MongoClient'), \
             patch('server.YouTubeShortsUploader', return_value=None), \
             patch('server.FacebookPageUploader', return_value=None):
            self.poster = NewsToInstagramPipeline()
        self.poster.access_token = 'test_ig_token'
        self.poster.account_id = '17841400000000000'
        self.poster.instagram_access_token = 'test_ig_token'
        self.poster.instagram_account_id = '17841400000000000'
        self.poster.db = MagicMock()
        self.poster.db.collection = None

    def _create_temp_video(self, content=b'\x00\x00\x00\x18ftypmp42' + b'0' * 1024):
        with tempfile.NamedTemporaryFile(delete=False, suffix='.mp4') as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        self.addCleanup(lambda: os.path.exists(tmp_path) and os.unlink(tmp_path))
        return tmp_path

    def test_upload_reel_resumable_happy_path(self):
        video_path = self._create_temp_video()
        file_size = os.path.getsize(video_path)

        init_resp = _make_response(200, {
            'id': 'creation_123',
            'uri': 'https://rupload.facebook.com/ig-api-upload/v21.0/creation_123'
        })
        upload_resp = _make_response(200, {'success': True})
        poll_in_progress = _make_response(200, {'status_code': 'IN_PROGRESS', 'status': 'Uploading'})
        poll_finished = _make_response(200, {'status_code': 'FINISHED', 'status': 'Ready'})
        publish_resp = _make_response(200, {'id': 'media_999'})

        with patch('server.requests.post', side_effect=[init_resp, upload_resp, publish_resp]) as mock_post, \
             patch('server.requests.get', side_effect=[poll_in_progress, poll_finished]) as mock_get, \
             patch('server.time.sleep'):
            result = self.poster.upload_reel_resumable(
                video_path=video_path,
                caption='Test Reel #news',
                share_to_feed=True,
                poll_timeout=30
            )

        self.assertTrue(result['success'])
        self.assertEqual(result['media_id'], 'media_999')
        self.assertEqual(result['post_id'], 'media_999')
        self.assertEqual(result['creation_id'], 'creation_123')
        self.assertEqual(result['status_code'], 'FINISHED')
        self.assertEqual(result['stage'], 'done')
        self.assertIsNone(result['error'])

        self.assertEqual(mock_post.call_count, 3)
        # Step 1: init
        init_call = mock_post.call_args_list[0]
        self.assertIn('/v21.0/17841400000000000/media', init_call[0][0])
        self.assertEqual(init_call[1]['data']['media_type'], 'REELS')
        self.assertEqual(init_call[1]['data']['upload_type'], 'resumable')
        self.assertNotIn('cover_url', init_call[1]['data'])

        # Step 2: upload binary with OAuth header
        upload_call = mock_post.call_args_list[1]
        self.assertEqual(upload_call[0][0], 'https://rupload.facebook.com/ig-api-upload/v21.0/creation_123')
        self.assertEqual(upload_call[1]['headers']['Authorization'], 'OAuth test_ig_token')
        self.assertEqual(upload_call[1]['headers']['offset'], '0')
        self.assertEqual(upload_call[1]['headers']['file_size'], str(file_size))

        # Step 3: poll
        self.assertEqual(mock_get.call_count, 2)

        # Step 4: publish
        publish_call = mock_post.call_args_list[2]
        self.assertIn('/v21.0/17841400000000000/media_publish', publish_call[0][0])
        self.assertEqual(publish_call[1]['data']['creation_id'], 'creation_123')

    def test_upload_reel_resumable_cover_url_inclusion_and_omission(self):
        video_path = self._create_temp_video()

        # Valid https cover_url -> included
        with patch('server.requests.post', side_effect=[
            _make_response(200, {'id': 'c1', 'uri': 'https://rupload.facebook.com/u1'}),
            _make_response(200, {'success': True}),
            _make_response(200, {'id': 'p1'}),
        ]) as mock_post, \
             patch('server.requests.get', return_value=_make_response(200, {'status_code': 'FINISHED'})), \
             patch('server.time.sleep'):
            res = self.poster.upload_reel_resumable(
                video_path=video_path,
                caption='Cap',
                cover_url='https://example.com/cover.jpg'
            )
            self.assertTrue(res['success'])
            self.assertEqual(mock_post.call_args_list[0][1]['data']['cover_url'], 'https://example.com/cover.jpg')

        # Invalid/empty cover_url -> omitted
        for bad_cover in ['', '   ', '/local/path.jpg', None]:
            with patch('server.requests.post', side_effect=[
                _make_response(200, {'id': 'c2', 'uri': 'https://rupload.facebook.com/u2'}),
                _make_response(200, {'success': True}),
                _make_response(200, {'id': 'p2'}),
            ]) as mock_post, \
                 patch('server.requests.get', return_value=_make_response(200, {'status_code': 'FINISHED'})), \
                 patch('server.time.sleep'):
                res = self.poster.upload_reel_resumable(
                    video_path=video_path,
                    caption='Cap',
                    cover_url=bad_cover
                )
                self.assertTrue(res['success'])
                self.assertNotIn('cover_url', mock_post.call_args_list[0][1]['data'])

    def test_upload_reel_resumable_error_and_expired_abort_without_publish(self):
        video_path = self._create_temp_video()

        for terminal_status in ('ERROR', 'EXPIRED'):
            with patch('server.requests.post', side_effect=[
                _make_response(200, {'id': 'c_err', 'uri': 'https://rupload.facebook.com/u_err'}),
                _make_response(200, {'success': True}),
            ]) as mock_post, \
                 patch('server.requests.get', return_value=_make_response(200, {
                     'status_code': terminal_status,
                     'status': 'Processing failed'
                 })), \
                 patch('server.time.sleep'):
                res = self.poster.upload_reel_resumable(video_path=video_path, caption='Cap')

            self.assertFalse(res['success'])
            self.assertEqual(res['stage'], 'poll')
            self.assertEqual(res['status_code'], terminal_status)
            # Only init and upload called; media_publish NEVER called
            self.assertEqual(mock_post.call_count, 2)
            for call in mock_post.call_args_list:
                self.assertNotIn('media_publish', call[0][0])

    def test_upload_reel_resumable_poll_timeout_without_publish(self):
        video_path = self._create_temp_video()

        # Simulate monotonic clock advancing past poll_timeout
        monotonic_values = [0.0, 0.0, 2.0, 5.0, 12.0]
        with patch('server.requests.post', side_effect=[
            _make_response(200, {'id': 'c_to', 'uri': 'https://rupload.facebook.com/u_to'}),
            _make_response(200, {'success': True}),
        ]) as mock_post, \
             patch('server.requests.get', return_value=_make_response(200, {'status_code': 'IN_PROGRESS'})), \
             patch('server.time.monotonic', side_effect=monotonic_values), \
             patch('server.time.sleep'):
            res = self.poster.upload_reel_resumable(
                video_path=video_path,
                caption='Cap',
                poll_timeout=10
            )

        self.assertFalse(res['success'])
        self.assertEqual(res['stage'], 'poll')
        self.assertIn('timed out', res['error'].lower())
        self.assertEqual(mock_post.call_count, 2)
        for call in mock_post.call_args_list:
            self.assertNotIn('media_publish', call[0][0])

    def test_upload_video_tmpfiles_and_catbox_no_dead_hosts(self):
        video_path = self._create_temp_video()

        # Host 1: tmpfiles.org -> rewrites to /dl/
        tmpfiles_ok = _make_response(200, {
            'status': 'success',
            'data': {'url': 'https://tmpfiles.org/12345/reel.mp4'}
        })
        with patch('server.requests.post', return_value=tmpfiles_ok) as mock_post:
            url = self.poster.upload_video(video_path)

        self.assertEqual(url, 'https://tmpfiles.org/dl/12345/reel.mp4')
        self.assertEqual(mock_post.call_count, 1)
        self.assertIn('tmpfiles.org', mock_post.call_args[0][0])

        # Host 1 fails -> Host 2: catbox.moe succeeds, and dead hosts uguu.se / 0x0.st never called
        tmpfiles_fail = _make_response(500, text='Internal error')
        catbox_ok = _make_response(200, text='https://files.catbox.moe/abcdef.mp4')
        with patch('server.requests.post', side_effect=[tmpfiles_fail, catbox_ok]) as mock_post:
            url2 = self.poster.upload_video(b'fake-mp4-bytes')

        self.assertEqual(url2, 'https://files.catbox.moe/abcdef.mp4')
        called_urls = [c[0][0] for c in mock_post.call_args_list]
        self.assertEqual(called_urls, [
            'https://tmpfiles.org/api/v1/upload',
            'https://catbox.moe/user/api.php',
        ])
        for u in called_urls:
            self.assertNotIn('uguu.se', u)
            self.assertNotIn('0x0.st', u)

    def test_post_article_to_instagram_respects_allow_image_fallback(self):
        video_path = self._create_temp_video()
        article = {
            'article_id': 'art_123',
            'title': 'Breaking News Headline',
            'url': 'https://example.com/news/123',
            'section': 'India'
        }

        self.poster.db = MagicMock()
        self.poster.db.collection = None
        self.poster.db.is_article_posted.return_value = False
        self.poster.youtube_uploader = None
        self.poster.facebook_uploader = None
        self.poster.get_random_hashtag_group = MagicMock(return_value='#news')
        self.poster.format_caption_with_hashtags = MagicMock(return_value='Breaking News Headline #news')
        self.poster.mark_article_as_posted = MagicMock()

        # Case 1: USE_INSTAGRAM_REELS=true and ALLOW_IMAGE_FALLBACK=false -> blocks static image fallback
        with patch.dict(os.environ, {'USE_INSTAGRAM_REELS': 'true', 'ALLOW_IMAGE_FALLBACK': 'false'}), \
             patch.object(Config, 'USE_INSTAGRAM_REELS', True), \
             patch.object(Config, 'ALLOW_IMAGE_FALLBACK', False), \
             patch.object(self.poster, 'generate_ai_analysis', return_value='AI analysis summary'), \
             patch.object(self.poster, 'create_instagram_caption', return_value='Caption text'), \
             patch.object(self.poster, 'get_article_image_url', return_value='https://example.com/img.jpg'), \
             patch.object(self.poster, 'add_text_to_image', return_value='https://example.com/processed.jpg'), \
             patch.object(self.poster, 'convert_image_to_video_reel', return_value=video_path), \
             patch.object(self.poster, 'upload_reel_resumable', return_value={'success': False, 'error': 'Meta error'}), \
             patch.object(self.poster, 'upload_video', return_value=None), \
             patch.object(self.poster, 'post_to_instagram_direct') as mock_ig_direct, \
             patch('server.requests.get', return_value=_make_response(200, text='')):
            result = self.poster.post_article_to_instagram(dict(article))

        self.assertFalse(result)
        mock_ig_direct.assert_not_called()

        # Case 2: USE_INSTAGRAM_REELS=true and ALLOW_IMAGE_FALLBACK=true -> allows static image fallback
        video_path2 = self._create_temp_video()
        with patch.dict(os.environ, {'USE_INSTAGRAM_REELS': 'true', 'ALLOW_IMAGE_FALLBACK': 'true'}), \
             patch.object(Config, 'USE_INSTAGRAM_REELS', True), \
             patch.object(Config, 'ALLOW_IMAGE_FALLBACK', True), \
             patch.object(self.poster, 'generate_ai_analysis', return_value='AI analysis summary'), \
             patch.object(self.poster, 'create_instagram_caption', return_value='Caption text'), \
             patch.object(self.poster, 'get_article_image_url', return_value='https://example.com/img.jpg'), \
             patch.object(self.poster, 'add_text_to_image', return_value='https://example.com/processed.jpg'), \
             patch.object(self.poster, 'convert_image_to_video_reel', return_value=video_path2), \
             patch.object(self.poster, 'upload_reel_resumable', return_value={'success': False, 'error': 'Meta error'}), \
             patch.object(self.poster, 'upload_video', return_value=None), \
             patch.object(self.poster, 'post_to_instagram_direct', return_value={'success': True, 'post_id': 'img_post_1'}) as mock_ig_direct2, \
             patch('server.requests.get', return_value=_make_response(200, text='')):
            result2 = self.poster.post_article_to_instagram(dict(article))

        self.assertTrue(result2)
        mock_ig_direct2.assert_called_once()
        self.assertEqual(mock_ig_direct2.call_args[0][0], 'https://example.com/processed.jpg')

        for path in (video_path, video_path2):
            if path and os.path.exists(path):
                os.remove(path)

    def test_get_pending_reel_stale_recovery_and_gridfs_fallback(self):
        mock_client = MagicMock()
        mock_qpost_db = MagicMock()
        mock_reels_col = MagicMock()
        mock_qpost_db.__getitem__.side_effect = lambda name: mock_reels_col if name == 'reels' else MagicMock()
        mock_qpost_db.reels = mock_reels_col
        mock_client.__getitem__.return_value = mock_qpost_db
        mock_client.qpost = mock_qpost_db

        self.poster.db = MagicMock()
        self.poster.db.client = mock_client
        self.poster.db.collection = None

        claimed_doc = {
            '_id': '507f1f77bcf86cd799439011',
            'article_id': 'art_gridfs_1',
            'headline': 'GridFS Reel Headline',
            'status': 'processing',
            'gridfs_id': '507f1f77bcf86cd799439022',
            'retry_count': 1,
        }
        mock_reels_col.find_one.return_value = None
        mock_reels_col.find.return_value = []
        mock_reels_col.find_one_and_update.side_effect = [claimed_doc, None]

        mock_fs_instance = MagicMock()
        mock_grid_out = MagicMock()
        mock_grid_out.read.return_value = b'gridfs_mp4_payload'
        mock_fs_instance.get.return_value = mock_grid_out

        with patch('server.gridfs.GridFS', return_value=mock_fs_instance):
            reel = self.poster.get_pending_reel_from_mongodb()

        self.assertEqual(mock_reels_col.update_many.call_count, 2)
        first_stale_filter = mock_reels_col.update_many.call_args_list[0][0][0]
        self.assertEqual(first_stale_filter['status'], 'processing')

        # Verify atomic claim
        mock_reels_col.find_one_and_update.assert_called_once()

        # Verify GridFS payload resolved
        self.assertIsNotNone(reel)
        self.assertEqual(reel['video_data'], b'gridfs_mp4_payload')
        self.assertEqual(reel['id'], '507f1f77bcf86cd799439011')
        from bson import ObjectId
        mock_fs_instance.get.assert_called_once_with(ObjectId('507f1f77bcf86cd799439022'))
        self.assertIn('last_error', mock_reels_col.update_many.call_args_list[0][0][1]['$set'])

    def test_post_pending_reel_partial_success_idempotency_and_max_retries(self):
        mock_client = MagicMock()
        mock_qpost_db = MagicMock()
        mock_reels_col = MagicMock()
        mock_qpost_db.__getitem__.side_effect = lambda name: mock_reels_col if name == 'reels' else MagicMock()
        mock_qpost_db.reels = mock_reels_col
        mock_client.__getitem__.return_value = mock_qpost_db
        mock_client.qpost = mock_qpost_db

        self.poster.db = MagicMock()
        self.poster.db.client = mock_client
        self.poster.db.collection = None
        self._mc_patch = patch('pymongo.MongoClient', return_value=mock_client)
        self._mc_patch.start()
        self.addCleanup(self._mc_patch.stop)

        # Run 1: IG fails, YouTube succeeds -> retry_count increments to 1, status -> pending, youtube_video_id persisted
        reel_run1 = {
            '_id': '507f1f77bcf86cd799439099',
            'article_id': 'art_partial_1',
            'headline': 'Partial Success Test',
            'caption': 'Test Caption',
            'video_data': b'\x00\x00\x00\x18ftypmp42' + b'1' * 512,
            'retry_count': 0,
            'status': 'processing',
        }

        mock_yt = MagicMock()
        mock_yt.is_configured.return_value = True
        mock_yt.create_short_from_article.return_value = {'success': True, 'video_id': 'yt_vid_777'}
        self.poster.youtube_uploader = mock_yt
        self.poster.facebook_uploader = None

        with patch.object(Config, 'REEL_MAX_RETRIES', 3), \
             patch('server.requests.get', return_value=_make_response(200, text='')), \
             patch.object(self.poster, 'is_reel_already_posted', return_value=False), \
             patch.object(self.poster, 'upload_reel_resumable', return_value={'success': False, 'error': 'IG down'}), \
             patch.object(self.poster, 'upload_video', return_value=None):
            ok1 = self.poster.post_pending_reel_from_mongodb(reel_run1)

        self.assertFalse(ok1)
        mock_yt.create_short_from_article.assert_called_once()

        # Check final update on Run 1 transitioned back to pending with retry_count=1
        final_update_1 = mock_reels_col.update_one.call_args_list[-1][0][1]['$set']
        self.assertEqual(final_update_1['status'], 'pending')
        self.assertEqual(final_update_1['retry_count'], 1)
        self.assertIsNone(final_update_1['processing_started_at'])

        # Run 2: Document already has youtube_video_id='yt_vid_777' -> YouTube MUST be skipped; IG succeeds -> posted!
        mock_reels_col.reset_mock()
        mock_yt.reset_mock()
        self.poster.youtube_uploader = mock_yt
        self.poster.facebook_uploader = None
        reel_run2 = {
            '_id': '507f1f77bcf86cd799439099',
            'article_id': 'art_partial_1',
            'headline': 'Partial Success Test',
            'caption': 'Test Caption',
            'video_data': b'\x00\x00\x00\x18ftypmp42' + b'1' * 512,
            'youtube_video_id': 'yt_vid_777',
            'platform_ids': {'youtube': 'yt_vid_777'},
            'retry_count': 1,
            'status': 'processing',
        }

        with patch.object(Config, 'REEL_MAX_RETRIES', 3), \
             patch('server.requests.get', return_value=_make_response(200, text='')), \
             patch.object(self.poster, 'upload_reel_resumable', return_value={'success': True, 'post_id': 'ig_post_888'}):
            ok2 = self.poster.post_pending_reel_from_mongodb(reel_run2)

        self.assertTrue(ok2)
        # YouTube was NOT called again (idempotency preserved)
        mock_yt.create_short_from_article.assert_not_called()
        final_update_2 = mock_reels_col.update_one.call_args_list[-1][0][1]['$set']
        self.assertEqual(final_update_2['status'], 'posted')

        # Run 3: Max retries reached -> status='failed', never stuck in 'processing'
        mock_reels_col.reset_mock()
        self.poster.youtube_uploader = None
        self.poster.facebook_uploader = None
        reel_run3 = {
            '_id': '507f1f77bcf86cd7994390aa',
            'article_id': 'art_fail_max',
            'headline': 'Max Retry Test',
            'caption': 'Test Caption',
            'video_data': b'\x00\x00\x00\x18ftypmp42' + b'1' * 512,
            'retry_count': 2,
            'status': 'processing',
        }

        with patch.object(Config, 'REEL_MAX_RETRIES', 3), \
             patch('server.requests.get', return_value=_make_response(200, text='')), \
             patch.object(self.poster, 'is_reel_already_posted', return_value=False), \
             patch.object(self.poster, 'upload_reel_resumable', side_effect=RuntimeError('Unexpected crash')):
            ok3 = self.poster.post_pending_reel_from_mongodb(reel_run3)

        self.assertFalse(ok3)
        final_update_3 = mock_reels_col.update_one.call_args_list[-1][0][1]['$set']
        self.assertEqual(final_update_3['status'], 'failed')
        self.assertEqual(final_update_3['retry_count'], 3)
        self.assertIsNone(final_update_3['processing_started_at'])

    def test_mongodb_setup_timedelta_import(self):
        self.assertTrue(hasattr(mongodb_setup, 'timedelta'))
        self.assertIs(mongodb_setup.timedelta, timedelta)


if __name__ == '__main__':
    unittest.main()

