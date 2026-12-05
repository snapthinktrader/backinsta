#!/usr/bin/env python3
"""
🎯 BackInsta - News to Instagram Automation Backend
Fetches news articles from Webstory backend and posts to Instagram using QPost
"""

import os
import sys
import re
import json
import time
import requests
import schedule
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
import logging
import tempfile
import gridfs
from bson import ObjectId
from pymongo import ReturnDocument

# Import local modules
from config import Config
from mongo_database import BackInstaDB, generate_article_id
from youtube_shorts import YouTubeShortsUploader
from facebook_uploader import FacebookPageUploader

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# ElevenLabs Configuration
ELEVENLABS_API_KEY = os.getenv('elevenlabspaliapi', '')
ELEVENLABS_VOICE_ID = "pMsXgVXv3BLzUgSXRplE"  # Pali voice ID
USE_VOICE_NARRATION = os.getenv('USE_VOICE_NARRATION', 'true').lower() == 'true'

class NewsToInstagramPipeline:
    """Main pipeline for fetching news and posting to Instagram"""
    
    def __init__(self):
        self.webstory_url = Config.WEBSTORY_API_URL
        self.qpost_url = Config.QPOST_API_URL
        self.access_token = Config.INSTAGRAM_ACCESS_TOKEN
        self.account_id = Config.INSTAGRAM_ACCOUNT_ID
        self.posted_articles = set()  # Track posted articles to avoid duplicates
        
        # Initialize BackInsta tracking database
        self.db = BackInstaDB(Config.MONGODB_URI)
        
        # Initialize YouTube Shorts uploader (if enabled)
        self.youtube_uploader = None
        use_youtube = os.getenv('USE_YOUTUBE_SHORTS', 'false').lower() == 'true'
        if use_youtube:
            try:
                self.youtube_uploader = YouTubeShortsUploader()
                logger.info("✅ YouTube Shorts uploader initialized")
            except Exception as e:
                logger.warning(f"⚠️ Could not initialize YouTube Shorts uploader: {e}")
        
        # Initialize Facebook Page uploader (if enabled)
        self.facebook_uploader = None
        use_facebook = os.getenv('USE_FACEBOOK_PAGE', 'true').lower() in ('true', '1', 'yes')
        if use_facebook:
            try:
                self.facebook_uploader = FacebookPageUploader()
                if self.facebook_uploader.is_configured():
                    logger.info("✅ Facebook Page uploader initialized")
                else:
                    logger.warning("⚠️ Facebook Page uploader not configured (missing token or ID)")
            except Exception as e:
                logger.warning(f"⚠️ Could not initialize Facebook Page uploader: {e}")
        
        # Initialize Webstory MongoDB connection
        self.webstory_db = None
        self.webstory_client = None
        try:
            from pymongo import MongoClient
            self.webstory_client = MongoClient(Config.WEBSTORY_MONGODB_URI, serverSelectionTimeoutMS=5000, tlsAllowInvalidCertificates=True)
            self.webstory_db = self.webstory_client.webstory
            # Test connection
            self.webstory_client.admin.command('ping')
            logger.info("✅ Connected to Webstory MongoDB")
        except Exception as e:
            logger.warning(f"⚠️ Could not connect to Webstory MongoDB: {e}")
            self.webstory_db = None
        
    def fetch_latest_news(self, section: str = 'home', limit: int = 10) -> List[Dict]:
        """
        Fetch latest news articles from NYT API (fresh content)
        
        Args:
            section: News section (home, politics, technology, business, etc.)
            limit: Number of articles to fetch
            
        Returns:
            List of article dictionaries
        """
        try:
            logger.info(f"📰 Fetching {limit} FRESH articles from NYT API for section: {section}")
            
            # Get NYT API key from environment
            nyt_api_key = os.getenv('NYT_API_KEY', 'LAi7B0DrisIZ7g0xD8t5NvjqjHGUfRri')
            
            # Map sections to NYT API sections
            nyt_section_map = {
                'home': 'home',
                'technology': 'technology',
                'business': 'business',
                'politics': 'politics',
                'sports': 'sports',
                'entertainment': 'arts'
            }
            
            nyt_section = nyt_section_map.get(section, 'home')
            
            # Fetch from NYT API
            nyt_url = f"https://api.nytimes.com/svc/topstories/v2/{nyt_section}.json?api-key={nyt_api_key}"
            
            try:
                logger.info(f"� Fetching from NYT API: {nyt_section}")
                response = requests.get(nyt_url, timeout=15)
                
                if response.status_code == 200:
                    data = response.json()
                    nyt_articles = data.get('results', [])
                    
                    # Get list of already posted article IDs and URLs
                    posted_urls = set()
                    posted_article_ids = set()
                    try:
                        if self.db is not None and self.db.collection is not None:
                            posted_docs = self.db.collection.find({}, {'article_url': 1, 'article_id': 1})
                            for doc in posted_docs:
                                if 'article_url' in doc:
                                    posted_urls.add(doc['article_url'])
                                if 'article_id' in doc:
                                    posted_article_ids.add(doc['article_id'])
                            logger.info(f"📋 Found {len(posted_urls)} already posted articles in database")
                    except Exception as e:
                        logger.warning(f"Could not fetch posted URLs: {e}")
                    
                    # Merge with memory cache
                    posted_urls.update(self.posted_articles)
                    
                    # Convert NYT articles to our format and filter out posted ones
                    articles = []
                    for nyt_article in nyt_articles:
                        url = nyt_article.get('url', '')
                        title = nyt_article.get('title', '')
                        
                        # Generate article ID to check for duplicates based on title
                        article_id = generate_article_id(title=title, url=url)
                        
                        # Skip if already posted (check both URL and article ID)
                        if url in posted_urls or article_id in posted_article_ids:
                            continue
                        
                        # Convert multimedia
                        multimedia = []
                        if nyt_article.get('multimedia'):
                            for media in nyt_article['multimedia']:
                                multimedia.append({
                                    'url': media.get('url', ''),
                                    'format': media.get('format', 'Standard Thumbnail'),
                                    'type': media.get('type', 'image')
                                })
                        
                        article = {
                            'article_id': article_id,  # ✅ ADD article_id to article dict
                            'title': nyt_article.get('title', ''),
                            'abstract': nyt_article.get('abstract', ''),
                            'url': url,
                            'section': nyt_article.get('section', section),
                            'source': 'New York Times',
                            'byline': nyt_article.get('byline', ''),
                            'published_date': nyt_article.get('published_date', ''),
                            'multimedia': multimedia
                        }
                        
                        articles.append(article)
                        
                        if len(articles) >= limit:
                            break
                    
                    logger.info(f"✅ Fetched {len(articles)} FRESH articles from NYT API")
                    logger.info(f"📊 Found {len(articles)} new articles to process")
                    return articles
                else:
                    logger.error(f"❌ NYT API returned status {response.status_code}")
                    
            except Exception as e:
                logger.error(f"❌ Failed to fetch from NYT API: {e}")
            
            logger.error("❌ Could not fetch articles from NYT API")
            return []
            
        except Exception as e:
            logger.error(f"❌ Error fetching news: {e}")
            return []
    
    def generate_ai_analysis(self, article: Dict) -> str:
        """
        Generate AI analysis/commentary for the article
        
        Args:
            article: Article dictionary
            
        Returns:
            AI-generated analysis text
        """
        try:
            # Use Groq API for AI analysis (with active key pool & model fallback)
            import os
            from groq import Groq

            # Collect active Groq API keys from environment
            raw_keys = os.getenv('GROQ_API_KEYS', '')
            keys_list = [k.strip() for k in raw_keys.split(',') if k.strip()]
            single_key = os.getenv('GROQ_API_KEY')
            if single_key and single_key not in keys_list:
                keys_list.insert(0, single_key.strip())

            if not keys_list:
                logger.warning("⚠️ No GROQ_API_KEY or GROQ_API_KEYS set, skipping AI analysis")
                return ""

            title = article.get('title', '')
            abstract = article.get('abstract', '')
            content = article.get('content', abstract)

            prompt = f"""You are a news analyst. Provide a brief, engaging 2-3 sentence analysis of this news article for social media.
Focus on key insights, implications, or interesting angles. Keep it conversational and engaging.

Title: {title}
Summary: {abstract}

Provide ONLY the analysis, no extra labels or formatting:"""

            models_to_try = [
                os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b"),
                "openai/gpt-oss-120b",
                "openai/gpt-oss-20b"
            ]

            completion = None
            last_err = None

            # Try across available active keys and models
            for key_idx, api_key in enumerate(keys_list):
                try:
                    client = Groq(api_key=api_key)
                    for model_name in models_to_try:
                        try:
                            completion = client.chat.completions.create(
                                messages=[
                                    {
                                        "role": "system",
                                        "content": "You are an expert news analyst who provides insightful commentary on current events. Your analysis should be professional, balanced, and informative."
                                    },
                                    {
                                        "role": "user",
                                        "content": prompt
                                    }
                                ],
                                model=model_name,
                                temperature=0.7,
                                max_tokens=300
                            )
                            if completion and completion.choices:
                                break
                        except Exception as m_err:
                            last_err = m_err
                            logger.warning(f"⚠️ Groq model {model_name} with key [{key_idx+1}/{len(keys_list)}] failed: {m_err}")
                    
                    if completion and completion.choices:
                        break
                except Exception as k_err:
                    last_err = k_err
                    logger.warning(f"⚠️ Groq client initialization with key [{key_idx+1}/{len(keys_list)}] failed: {k_err}")

            if not completion or not completion.choices:
                raise RuntimeError(f"All Groq keys and models failed: {last_err}")

            analysis = completion.choices[0].message.content.strip()
            logger.info(f"✅ Generated AI analysis: {analysis[:100]}...")
            return analysis
            
        except Exception as e:
            logger.warning(f"⚠️ Could not generate AI analysis: {e}")
            return ""
    
    def create_instagram_caption(self, article: Dict) -> str:
        """
        Create Instagram-friendly caption from article
        
        Args:
            article: Article dictionary with title, abstract, etc.
            
        Returns:
            Instagram caption string
        """
        title = article.get('title', 'Breaking News')
        abstract = article.get('abstract', '')
        section = article.get('section', 'News')
        url = article.get('url', '')
        
        # Create engaging caption
        caption = f"📰 {title}\n\n"
        
        # Add AI analysis if available
        ai_analysis = self.generate_ai_analysis(article)
        if ai_analysis:
            caption += f"💡 {ai_analysis}\n\n"
        elif abstract:
            # Fallback to abstract if no AI analysis
            max_len = Config.MAX_ABSTRACT_LENGTH
            short_abstract = abstract[:max_len] + "..." if len(abstract) > max_len else abstract
            caption += f"{short_abstract}\n\n"
        
        # Add section hashtag
        section_hashtag = f"#{section.replace(' ', '').replace('-', '')}"
        caption += f"{section_hashtag} #News #BreakingNews #Trending\n\n"
        
        # Generate direct article URL on Forexyy
        slug = ""
        if url:
            slug = url.split('/')[-1].replace('.html', '')
        if not slug and title:
            import re
            slug = re.sub(r'[^a-zA-Z0-9]+', '-', title.lower()).strip('-')
        
        forexyy_url = f"https://forexyy.com/article/{slug}" if slug else "https://forexyy.com"
        caption += f"🎧 Listen & Read full AI analysis:\n🔗 {forexyy_url}\n\n"
        caption += f"📱 Follow @forexyy for daily AI-powered news analysis!"
        
        return caption
    
    def add_text_to_image(self, image_url: str, title: str, section: str) -> Optional[str]:
        """
        Download image, add text overlay, and return URL to processed image
        
        Args:
            image_url: Original image URL
            title: Article title to overlay
            section: Article section for branding
            
        Returns:
            URL to processed image or original URL if processing fails
        """
        try:
            from PIL import Image, ImageDraw, ImageFont
            import io
            import textwrap
            
            # Download image
            response = requests.get(image_url, timeout=15)
            if response.status_code != 200:
                return image_url
            
            img = Image.open(io.BytesIO(response.content))
            
            # Handle EXIF orientation and strip metadata
            from PIL import ImageOps
            img = ImageOps.exif_transpose(img)  # Auto-rotate based on EXIF
            
            # Convert to RGB if necessary
            if img.mode != 'RGB':
                img = img.convert('RGB')
            
            original_width, original_height = img.size
            
            # Convert landscape images to portrait by cropping to 9:16 ratio (Instagram Reels)
            if original_width > original_height:
                logger.info(f"🔄 Converting landscape image ({original_width}x{original_height}) to portrait...")
                
                # Calculate target dimensions for 9:16 portrait ratio (Reels)
                # Keep the height, calculate new width
                target_height = original_height
                target_width = int(target_height * 0.5625)  # 9:16 ratio (9/16 = 0.5625)
                
                # If calculated width is larger than original, adjust based on width
                if target_width > original_width:
                    target_width = original_width
                    target_height = int(target_width * 1.7778)  # 16:9 ratio (16/9 = 1.7778)
                
                # Crop from center
                left = (original_width - target_width) // 2
                top = (original_height - target_height) // 2
                right = left + target_width
                bottom = top + target_height
                
                img = img.crop((left, top, right, bottom))
                
                # Upscale to Instagram Reels recommended size (1080x1920)
                img = img.resize((1080, 1920), Image.Resampling.LANCZOS)
                width, height = img.size
                logger.info(f"✅ Cropped and upscaled to Reels portrait: {width}x{height}")
            else:
                # For portrait/square images, ensure 9:16 aspect ratio for Reels
                width, height = img.size
                if width < 1080 or height < 1920:
                    # Upscale maintaining aspect ratio
                    scale = max(1080/width, 1920/height)
                    new_width = int(width * scale)
                    new_height = int(height * scale)
                    img = img.resize((new_width, new_height), Image.Resampling.LANCZOS)
                    width, height = img.size
                    logger.info(f"✅ Upscaled to {width}x{height} for better quality")
            
            # Create drawing context
            draw = ImageDraw.Draw(img)
            
            # Calculate positions with centered content and proper spacing
            padding = 30  # Increased padding
            small_margin = 8  # extra margin inside overlay

            # Define overlay size bounds (as fractions of image height)
            min_overlay_ratio = 0.12  # at least 12% of image height
            max_overlay_ratio = 0.25  # at most 25% of image height (reduced to show more image)
            min_overlay_px = int(height * min_overlay_ratio)
            max_overlay_px = int(height * max_overlay_ratio)

            # Start with a smaller font size for compact overlay
            base_font_size = max(60, int(width / 15))  # Reduced from width/10 to width/15
            
            # Function to get cross-platform font
            def get_font(size):
                """Try to load a good quality font across different platforms"""
                font_paths = [
                    # macOS
                    "/System/Library/Fonts/Helvetica.ttc",
                    "/System/Library/Fonts/SFNSDisplay.ttf",
                    # Linux (Ubuntu/Debian)
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                    # Alternative Linux paths
                    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
                    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
                ]
                
                for font_path in font_paths:
                    try:
                        font = ImageFont.truetype(font_path, size)
                        logger.info(f"✅ Using font: {font_path} (size: {size}px)")
                        return font
                    except:
                        continue
                
                # Fallback to default font with size
                logger.warning(f"⚠️ No TrueType font found, using default font")
                try:
                    # Try to use default with size parameter (Pillow 10+)
                    return ImageFont.load_default(size=size)
                except:
                    # Older Pillow versions
                    return ImageFont.load_default()
            
            # Function to wrap text and return layout metrics
            def wrap_and_check_fit(font_size):
                title_font = get_font(font_size)
                section_font = get_font(int(font_size * 0.7))
                
                # Wrap title text using actual font measurements
                available_width = width - (2 * padding)
                
                # Smart text wrapping - split into lines that fit
                words = title.split()
                lines = []
                current_line = []
                
                for word in words:
                    test_line = ' '.join(current_line + [word])
                    bbox = draw.textbbox((0, 0), test_line, font=title_font)
                    text_width = bbox[2] - bbox[0]
                    
                    if text_width <= available_width:
                        current_line.append(word)
                    else:
                        if current_line:
                            lines.append(' '.join(current_line))
                            current_line = [word]
                        else:
                            lines.append(word)
                
                if current_line:
                    lines.append(' '.join(current_line))
                
                # Calculate total height needed for overlay content (including padding)
                section_height = int(font_size * 0.9)  # Section tag height
                title_height = len(lines) * int(font_size * 1.15)  # All title lines
                content_height = section_height + title_height
                total_height = content_height + (2 * padding) + small_margin

                return title_font, section_font, lines, total_height
            
            # Try decreasing font sizes until content height fits within max_overlay_px.
            # Enforce a minimum readable font size (reduced for 25% overlay)
            MIN_READABLE_FONT = 45  # Reduced from 70px to fit in 25% overlay
            chosen_font = None
            chosen_lines = None
            chosen_content_height = None
            for attempt_size in range(base_font_size, MIN_READABLE_FONT - 1, -2):  # Stop at min readable
                title_font, section_font, title_lines, required_total = wrap_and_check_fit(attempt_size)
                # If required overlay height fits within maximum allowed, choose it
                if required_total <= max_overlay_px:
                    chosen_font = attempt_size
                    chosen_lines = title_lines
                    chosen_content_height = required_total
                    break
            if chosen_font is None:
                # Use minimum readable font even if it's slightly large
                chosen_font = MIN_READABLE_FONT
                title_font, section_font, chosen_lines, chosen_content_height = wrap_and_check_fit(chosen_font)
                logger.info(f"⚠️ Using minimum font {MIN_READABLE_FONT}px - overlay may exceed ideal size")
                logger.warning("⚠️ Text is long; using minimum font and allowing overlay to hit max height")

            # Compute final overlay height tightly based on content, clamped between min and max
            overlay_height = max(min_overlay_px, min(chosen_content_height, max_overlay_px))
            overlay_start = height - overlay_height
            logger.info(f"🔧 Font size: {chosen_font}px for {len(chosen_lines)} lines")
            logger.info(f"🔧 Computed overlay height: {overlay_height}px (content needed: {chosen_content_height}px)")

            # Load final fonts for rendering
            title_font = get_font(chosen_font)
            section_font = get_font(int(chosen_font * 0.7))

            # No black overlay - text will be directly on image with outline/shadow for readability
            # Convert to RGBA for transparency support
            img = img.convert('RGBA')
            
            # Create a transparent overlay layer for drawing text
            txt_layer = Image.new('RGBA', (width, height), (255, 255, 255, 0))
            draw = ImageDraw.Draw(txt_layer)

            # Function to draw text with outline for better readability on any background
            def draw_text_with_outline(xy, text, font, fill_color, outline_color=(0, 0, 0, 255), outline_width=3):
                x, y = xy
                # Draw outline
                for adj_x in range(-outline_width, outline_width + 1):
                    for adj_y in range(-outline_width, outline_width + 1):
                        if adj_x != 0 or adj_y != 0:
                            draw.text((x + adj_x, y + adj_y), text, font=font, fill=outline_color)
                # Draw main text
                draw.text((x, y), text, font=font, fill=fill_color)

            # Calculate starting position for text at bottom
            overlay_start = height - overlay_height
            current_y = overlay_start + padding
            
            # 1. Draw section tag at top (smaller, elegant) with outline
            section_text = f"#{section.upper()}"
            draw_text_with_outline((padding, current_y), section_text, section_font, (255, 215, 0, 255))
            current_y += int(base_font_size * 0.9)
            
            # 2. Draw title with better spacing between lines and outline
            wrapped_title = '\n'.join(chosen_lines)
            title_lines = wrapped_title.split('\n')
            for line in title_lines:
                draw_text_with_outline((padding, current_y), line, title_font, (255, 255, 255, 255))
                current_y += int(base_font_size * 1.15)  # Tighter line spacing
            
            # 3. Add forexyy.com logo watermark in top-right corner
            try:
                logo_path = os.path.join(os.path.dirname(__file__), 'forexyy_logo.png')
                if os.path.exists(logo_path):
                    logo = Image.open(logo_path).convert('RGBA')
                    # Resize logo to be 15% of image width, maintaining aspect ratio
                    logo_width = int(width * 0.15)
                    logo_ratio = logo_width / logo.width
                    logo_height = int(logo.height * logo_ratio)
                    logo = logo.resize((logo_width, logo_height), Image.Resampling.LANCZOS)
                    
                    # Position in top-right corner with some padding
                    logo_x = width - logo_width - 20
                    logo_y = 20
                    txt_layer.paste(logo, (logo_x, logo_y), logo)
                    logger.info(f"✅ Added forexyy.com logo watermark: {logo_width}x{logo_height}px")
                else:
                    logger.warning(f"⚠️ Logo not found at {logo_path}")
            except Exception as e:
                logger.warning(f"⚠️ Could not add logo watermark: {e}")
            
            # Composite the text layer onto the image
            img = Image.alpha_composite(img, txt_layer)
            # Convert back to RGB for JPEG
            img = img.convert('RGB')
            
            # Save to BytesIO with maximum quality for sharp text
            output = io.BytesIO()
            # Strip EXIF and save with MAXIMUM quality (100 for sharpest text)
            img.save(output, format='JPEG', quality=100, optimize=False, subsampling=0, exif=b'')
            output.seek(0)
            
            # Upload to a temporary storage or return as base64
            # For now, we'll save locally and upload
            import tempfile
            import base64
            
            temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.jpg')
            temp_file.write(output.getvalue())
            temp_file.close()
            
            # Upload to imgbb or similar service for Instagram
            # For now, return local path - Instagram API needs public URL
            logger.info(f"✅ Created image with text overlay: {temp_file.name}")
            
            # Convert to base64 data URL for Instagram Graph API
            img_data = base64.b64encode(output.getvalue()).decode()
            
            # Note: Instagram Graph API requires publicly accessible URLs
            # We need to upload this to a CDN or image hosting service
            # For now, we'll try to upload to imgbb
            uploaded_url = self.upload_image(output.getvalue())
            
            if uploaded_url:
                logger.info(f"✅ Text overlay image uploaded successfully: {uploaded_url}")
                # Return both URL and local path (for video creation)
                return {'url': uploaded_url, 'local_path': temp_file.name}
            else:
                logger.warning("⚠️ Failed to upload overlay image, using original image instead")
                return {'url': image_url, 'local_path': temp_file.name}
            
        except Exception as e:
            logger.error(f"❌ Could not add text to image: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())
            return image_url
    
    def upload_image(self, image_bytes: bytes) -> Optional[str]:
        """Upload image to imgur or imgbb (imgur first, more Instagram-compatible)"""
        import base64
        
        # Try imgur first (more Instagram-compatible)
        try:
            logger.info(f"📤 Uploading to imgur (size: {len(image_bytes)} bytes)...")
            headers = {'Authorization': 'Client-ID 546c25a59c58ad7'}  # Public anonymous client
            img_b64 = base64.b64encode(image_bytes).decode()
            
            response = requests.post(
                'https://api.imgur.com/3/image',
                headers=headers,
                data={'image': img_b64},
                timeout=30
            )
            
            if response.status_code == 200:
                data = response.json()
                url = data['data']['link']
                logger.info(f"✅ Uploaded to imgur: {url}")
                return url
            else:
                logger.warning(f"⚠️ imgur upload failed (HTTP {response.status_code}): {response.text}")
        except Exception as imgur_error:
            logger.warning(f"⚠️ imgur upload exception: {str(imgur_error)}")
            
        # Fallback: Try imgbb
        try:
            api_key = Config.IMGBB_API_KEY
            
            if api_key:
                logger.info(f"📤 Trying imgbb as fallback (size: {len(image_bytes)} bytes)...")
                img_b64 = base64.b64encode(image_bytes).decode()
                
                response = requests.post(
                    'https://api.imgbb.com/1/upload',
                    data={
                        'key': api_key,
                        'image': img_b64
                    },
                    timeout=30
                )
                
                if response.status_code == 200:
                    data = response.json()
                    url = data['data']['url']
                    logger.info(f"✅ Uploaded to imgbb: {url}")
                    return url
                else:
                    logger.error(f"❌ imgbb upload failed (HTTP {response.status_code}): {response.text}")
            else:
                logger.warning("⚠️ IMGBB_API_KEY not configured for fallback")
                
        except Exception as e:
            logger.error(f"❌ Image upload exception: {str(e)}")

        return None

    def upload_reel_resumable(
        self,
        video_path: str,
        caption: str,
        cover_url: Optional[str] = None,
        share_to_feed: bool = True,
        poll_timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Upload and publish an Instagram Reel via Graph API resumable upload (rupload)."""
        creation_id: Optional[str] = None
        try:
            if not video_path or not os.path.exists(video_path):
                return {
                    'success': False,
                    'media_id': None,
                    'post_id': None,
                    'creation_id': None,
                    'status_code': None,
                    'error': f'Video file not found: {video_path}',
                    'stage': 'validate',
                }
            file_size = os.path.getsize(video_path)
            if file_size <= 0:
                return {
                    'success': False,
                    'media_id': None,
                    'post_id': None,
                    'creation_id': None,
                    'status_code': None,
                    'error': f'Video file is empty: {video_path}',
                    'stage': 'validate',
                }
        except OSError as e:
            return {
                'success': False,
                'media_id': None,
                'post_id': None,
                'creation_id': None,
                'status_code': None,
                'error': f'Failed to inspect video file: {e}',
                'stage': 'validate',
            }

        def _is_rate_limit(resp_data: Any) -> bool:
            if not isinstance(resp_data, dict):
                return False
            err = resp_data.get('error')
            if isinstance(err, dict):
                if err.get('code') == 4:
                    return True
                msg = str(err.get('message', '')).lower()
                if 'rate limit' in msg:
                    return True
            return False

        # Step 1: Initialize resumable Reel upload container
        try:
            init_url = f'https://graph.facebook.com/v21.0/{self.account_id}/media'
            init_data: Dict[str, Any] = {
                'media_type': 'REELS',
                'upload_type': 'resumable',
                'caption': caption,
                'share_to_feed': 'true' if share_to_feed else 'false',
                'access_token': self.access_token,
            }
            if isinstance(cover_url, str) and cover_url.strip().startswith(('http://', 'https://')):
                init_data['cover_url'] = cover_url.strip()

            init_resp = requests.post(init_url, data=init_data, timeout=(15, 30))
            try:
                init_json = init_resp.json()
            except ValueError:
                init_json = {}

            if init_resp.status_code != 200 or not isinstance(init_json, dict) or not init_json.get('id') or not init_json.get('uri'):
                err_msg = f'Init failed (HTTP {init_resp.status_code}): {init_resp.text}'
                if _is_rate_limit(init_json):
                    err_msg = f'Rate limit during init: {err_msg}'
                return {
                    'success': False,
                    'media_id': None,
                    'post_id': None,
                    'creation_id': init_json.get('id') if isinstance(init_json, dict) else None,
                    'status_code': None,
                    'error': err_msg,
                    'stage': 'init',
                }

            creation_id = str(init_json['id'])
            upload_uri = str(init_json['uri'])
        except (requests.RequestException, ValueError, OSError) as e:
            return {
                'success': False,
                'media_id': None,
                'post_id': None,
                'creation_id': creation_id,
                'status_code': None,
                'error': f'Init exception: {e}',
                'stage': 'init',
            }

        # Step 2: Stream binary video payload to rupload URI
        try:
            upload_headers = {
                'Authorization': f'OAuth {self.access_token}',
                'offset': '0',
                'file_size': str(file_size),
                'Content-Type': 'application/octet-stream',
            }
            with open(video_path, 'rb') as fp:
                up_resp = requests.post(upload_uri, headers=upload_headers, data=fp, timeout=(15, 180))

            try:
                up_json = up_resp.json()
            except ValueError:
                up_json = {}

            has_error = isinstance(up_json, dict) and ('error' in up_json or up_json.get('success') is False)
            if up_resp.status_code != 200 or has_error:
                err_msg = f'Upload failed (HTTP {up_resp.status_code}): {up_resp.text}'
                if _is_rate_limit(up_json):
                    err_msg = f'Rate limit during upload: {err_msg}'
                return {
                    'success': False,
                    'media_id': None,
                    'post_id': None,
                    'creation_id': creation_id,
                    'status_code': None,
                    'error': err_msg,
                    'stage': 'upload',
                }
        except (requests.RequestException, ValueError, OSError) as e:
            return {
                'success': False,
                'media_id': None,
                'post_id': None,
                'creation_id': creation_id,
                'status_code': None,
                'error': f'Upload exception: {e}',
                'stage': 'upload',
            }

        # Step 3: Poll container status until FINISHED
        effective_timeout = poll_timeout if poll_timeout is not None else Config.REEL_POLL_TIMEOUT_SECONDS
        start_time = time.monotonic()
        deadline = start_time + max(0, effective_timeout)
        status_url = f'https://graph.facebook.com/v21.0/{creation_id}'
        first_poll = True
        last_status_code: Optional[str] = None

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {
                        'success': False,
                        'media_id': None,
                        'post_id': None,
                        'creation_id': creation_id,
                        'status_code': last_status_code or 'TIMEOUT',
                        'error': f'Reel processing timed out after {effective_timeout}s',
                        'stage': 'poll',
                    }

                if first_poll:
                    sleep_sec = min(2.0, remaining)
                    first_poll = False
                else:
                    elapsed = time.monotonic() - start_time
                    interval = 3.0 if elapsed < 30.0 else 5.0
                    sleep_sec = min(interval, remaining)

                if sleep_sec > 0:
                    time.sleep(sleep_sec)

                poll_resp = requests.get(
                    status_url,
                    params={'fields': 'status_code,status', 'access_token': self.access_token},
                    timeout=(10, 20),
                )
                try:
                    poll_json = poll_resp.json()
                except ValueError:
                    poll_json = {}

                if poll_resp.status_code != 200 or not isinstance(poll_json, dict):
                    err_msg = f'Poll failed (HTTP {poll_resp.status_code}): {poll_resp.text}'
                    if _is_rate_limit(poll_json):
                        err_msg = f'Rate limit during poll: {err_msg}'
                    return {
                        'success': False,
                        'media_id': None,
                        'post_id': None,
                        'creation_id': creation_id,
                        'status_code': last_status_code,
                        'error': err_msg,
                        'stage': 'poll',
                    }

                status_code = str(poll_json.get('status_code') or '').upper()
                last_status_code = status_code or last_status_code

                if status_code == 'FINISHED':
                    break
                if status_code in ('ERROR', 'EXPIRED'):
                    detail = poll_json.get('status') or status_code
                    return {
                        'success': False,
                        'media_id': None,
                        'post_id': None,
                        'creation_id': creation_id,
                        'status_code': status_code,
                        'error': f'Reel container processing failed ({status_code}): {detail}',
                        'stage': 'poll',
                    }
        except (requests.RequestException, ValueError, OSError) as e:
            return {
                'success': False,
                'media_id': None,
                'post_id': None,
                'creation_id': creation_id,
                'status_code': last_status_code,
                'error': f'Poll exception: {e}',
                'stage': 'poll',
            }

        # Step 4: Publish finished Reel container
        try:
            pub_url = f'https://graph.facebook.com/v21.0/{self.account_id}/media_publish'
            pub_resp = requests.post(
                pub_url,
                data={'creation_id': creation_id, 'access_token': self.access_token},
                timeout=(15, 30),
            )
            try:
                pub_json = pub_resp.json()
            except ValueError:
                pub_json = {}

            if pub_resp.status_code != 200 or not isinstance(pub_json, dict) or not pub_json.get('id'):
                err_msg = f'Publish failed (HTTP {pub_resp.status_code}): {pub_resp.text}'
                if _is_rate_limit(pub_json):
                    err_msg = f'Rate limit during publish: {err_msg}'
                return {
                    'success': False,
                    'media_id': None,
                    'post_id': None,
                    'creation_id': creation_id,
                    'status_code': 'FINISHED',
                    'error': err_msg,
                    'stage': 'publish',
                }

            post_id = str(pub_json['id'])
            return {
                'success': True,
                'media_id': post_id,
                'post_id': post_id,
                'instagram_url': f'https://www.instagram.com/reel/{post_id}/',
                'creation_id': creation_id,
                'status_code': 'FINISHED',
                'error': None,
                'stage': 'done',
            }
        except (requests.RequestException, ValueError, OSError) as e:
            return {
                'success': False,
                'media_id': None,
                'post_id': None,
                'creation_id': creation_id,
                'status_code': 'FINISHED',
                'error': f'Publish exception: {e}',
                'stage': 'publish',
            }

    def upload_video(self, video_data) -> Optional[str]:
        """Upload video (bytes/bytearray or str path) to tmpfiles.org with catbox.moe fallback."""
        is_path = isinstance(video_data, (str, os.PathLike))
        if is_path and not os.path.exists(video_data):
            logger.error(f"❌ Video file does not exist for upload_video: {video_data}")
            return None

        # Host 1: tmpfiles.org
        try:
            if is_path:
                with open(video_data, 'rb') as fp:
                    response = requests.post(
                        'https://tmpfiles.org/api/v1/upload',
                        files={'file': ('reel.mp4', fp, 'video/mp4')},
                        timeout=(10, 60),
                    )
            else:
                raw_bytes = bytes(video_data)
                response = requests.post(
                    'https://tmpfiles.org/api/v1/upload',
                    files={'file': ('reel.mp4', raw_bytes, 'video/mp4')},
                    timeout=(10, 60),
                )

            if response.status_code == 200:
                res_data = response.json()
                raw_url = (res_data.get('data') or {}).get('url', '') if isinstance(res_data, dict) else ''
                if isinstance(raw_url, str) and raw_url.startswith(('http://', 'https://')):
                    if raw_url.startswith('https://tmpfiles.org/'):
                        dl_url = 'https://tmpfiles.org/dl/' + raw_url[len('https://tmpfiles.org/'):]
                    elif raw_url.startswith('http://tmpfiles.org/'):
                        dl_url = 'https://tmpfiles.org/dl/' + raw_url[len('http://tmpfiles.org/'):]
                    else:
                        dl_url = raw_url
                    logger.info(f"✅ Uploaded video to tmpfiles.org: {dl_url}")
                    return dl_url
                logger.warning(f"⚠️ tmpfiles.org returned unexpected response: {response.text}")
            else:
                logger.warning(f"⚠️ tmpfiles.org upload failed (HTTP {response.status_code}): {response.text}")
        except Exception as e:
            logger.warning(f"⚠️ tmpfiles.org upload exception: {e}")

        # Host 2: catbox.moe
        try:
            if is_path:
                with open(video_data, 'rb') as fp:
                    response = requests.post(
                        'https://catbox.moe/user/api.php',
                        data={'reqtype': 'fileupload'},
                        files={'fileToUpload': ('video.mp4', fp, 'video/mp4')},
                        timeout=(10, 60),
                    )
            else:
                raw_bytes = bytes(video_data)
                response = requests.post(
                    'https://catbox.moe/user/api.php',
                    data={'reqtype': 'fileupload'},
                    files={'fileToUpload': ('video.mp4', raw_bytes, 'video/mp4')},
                    timeout=(10, 60),
                )

            if response.status_code == 200:
                url = response.text.strip()
                if url.startswith('http'):
                    logger.info(f"✅ Uploaded video to Catbox: {url}")
                    return url
                logger.warning(f"⚠️ Catbox returned unexpected response: {url}")
            else:
                logger.warning(f"⚠️ Catbox upload failed (HTTP {response.status_code}): {response.text}")
        except Exception as e:
            logger.warning(f"⚠️ Catbox upload exception: {e}")

        logger.error("❌ All video upload services failed")
        return None
    
    def get_article_image_url(self, article: Dict) -> Optional[str]:
        """
        Extract image URL from article multimedia
        
        Args:
            article: Article dictionary
            
        Returns:
            Image URL or None
        """
        multimedia = article.get('multimedia', [])
        
        if not multimedia or len(multimedia) == 0:
            logger.warning(f"⚠️ No multimedia found for article: {article.get('title', 'Unknown')}")
            return None
        
        # Try to find a suitable image
        for media in multimedia:
            if media.get('format') in ['superJumbo', 'threeByTwoSmallAt2X', 'Standard Thumbnail']:
                return media.get('url')
        
        # Fallback to first image
        return multimedia[0].get('url') if multimedia else None
    
    def download_and_buffer_image(self, image_url: str, username: str = 'virall_official') -> Optional[str]:
        """
        Download image and store in QPost buffer
        
        Args:
            image_url: URL of the image to download
            username: QPost username
            
        Returns:
            Buffer ID if successful, None otherwise
        """
        try:
            logger.info(f"📥 Downloading image: {image_url[:50]}...")
            
            # Download image
            image_response = requests.get(image_url, timeout=15)
            if image_response.status_code != 200:
                logger.error(f"❌ Failed to download image: {image_response.status_code}")
                return None
            
            # Store in buffer via QPost API
            buffer_endpoint = f"{self.qpost_url}/buffer"
            
            files = {
                'file': ('article_image.jpg', image_response.content, 'image/jpeg')
            }
            data = {
                'username': username,
                'media_type': 'image',
                'original_url': image_url
            }
            
            buffer_response = requests.post(buffer_endpoint, files=files, data=data, timeout=30)
            
            if buffer_response.status_code == 200:
                result = buffer_response.json()
                buffer_id = result.get('buffer_id')
                logger.info(f"✅ Image buffered successfully: {buffer_id}")
                return buffer_id
            else:
                logger.error(f"❌ Failed to buffer image: {buffer_response.text}")
                return None
                
        except Exception as e:
            logger.error(f"❌ Error downloading/buffering image: {e}")
            return None
    
    def generate_voice_narration(self, headline: str, ai_analysis: str) -> Optional[str]:
        """
        Generate voice narration using ElevenLabs Pali voice
        
        Args:
            headline: Article headline
            ai_analysis: AI-generated analysis
            
        Returns:
            Path to generated audio file or None if failed
        """
        if not USE_VOICE_NARRATION:
            logger.info("ℹ️ Voice narration disabled (set USE_VOICE_NARRATION=true to enable)")
            return None
            
        if not ELEVENLABS_API_KEY:
            logger.warning("⚠️ ElevenLabs API key not found in environment")
            return None
            
        try:
            logger.info("🎤 Generating voice narration with ElevenLabs Pali...")
            
            # Create narration script: Headline + AI Analysis
            narration_text = f"{headline}. {ai_analysis}"
            
            # Trim if too long (ElevenLabs has character limits)
            if len(narration_text) > 500:
                narration_text = narration_text[:497] + "..."
            
            logger.info(f"📝 Narration text ({len(narration_text)} chars): {narration_text[:100]}...")
            
            # ElevenLabs API endpoint
            url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
            
            headers = {
                "Accept": "audio/mpeg",
                "Content-Type": "application/json",
                "xi-api-key": ELEVENLABS_API_KEY
            }
            
            data = {
                "text": narration_text,
                "model_id": "eleven_multilingual_v2",  # Best quality model for Pali voice
                "voice_settings": {
                    "stability": 0.50,  # Balanced stability for professional news tone (0.5 = default/optimal for Pali)
                    "similarity_boost": 1.0,  # Maximum similarity to original Pali voice (use exact voice characteristics)
                    "style": 0.0,  # No style exaggeration - pure Pali voice as-is
                    "use_speaker_boost": True  # Enhance clarity and projection for news delivery
                },
                "output_format": "mp3_44100_128"  # High quality 44.1kHz, 128kbps
            }
            
            response = requests.post(url, json=data, headers=headers, timeout=30)
            
            if response.status_code == 200:
                # Save audio to temporary file
                temp_audio = tempfile.NamedTemporaryFile(delete=False, suffix='.mp3')
                temp_audio.write(response.content)
                temp_audio.close()
                
                # Use original audio without modification to preserve Pali's natural voice quality
                audio_duration = len(response.content) / 16000  # Rough estimate
                logger.info(f"✅ Voice narration generated with Pali voice: {temp_audio.name} (~{audio_duration:.1f}s)")
                return temp_audio.name
            else:
                logger.error(f"❌ ElevenLabs API error: {response.status_code} - {response.text}")
                return None
                
        except Exception as e:
            logger.error(f"❌ Failed to generate voice narration: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return None
    
    def convert_image_to_video_reel(self, image_path: str, duration: int = 7, audio_path: Optional[str] = None) -> Optional[str]:
        """
        Convert static image to video Reel with zoom animation and background music
        
        Args:
            image_path: Path to the image file
            duration: Video duration in seconds (default 7)
            
        Returns:
            Path to created video file or None if failed
        """
        try:
            # MoviePy v2.x uses different import path
            try:
                from moviepy import ImageClip, AudioFileClip, CompositeVideoClip, CompositeAudioClip
            except ImportError:
                # Fallback for older MoviePy versions
                from moviepy.editor import ImageClip, AudioFileClip, CompositeVideoClip, CompositeAudioClip
            
            import numpy as np
            import tempfile
            from audio_config import get_audio_path, USE_AUDIO
            
            logger.info(f"🎬 Converting image to {duration}s video Reel (static)...")
            
            # Create image clip
            clip = ImageClip(image_path, duration=duration)
            
            # Use the actual image dimensions (1080x1350 for our portrait images)
            # This works for both Instagram Reels and YouTube Shorts
            # YouTube Shorts accepts 9:16, but also accepts other portrait ratios
            from PIL import Image
            img = Image.open(image_path)
            w, h = img.size
            logger.info(f"📐 Video dimensions from image: {w}x{h}")
            
            # Resize to match image dimensions (no distortion)
            video_clip = clip.resized((w, h))
            
            # Try to add audio (voice narration or background music)
            final_clip = video_clip
            
            # Priority 1: Voice narration (if provided)
            if audio_path and os.path.exists(audio_path):
                try:
                    logger.info(f"🎤 Adding voice narration: {audio_path}")
                    audio = AudioFileClip(audio_path)
                    
                    # Adjust video duration to match audio if needed
                    actual_duration = audio.duration
                    if actual_duration > duration:
                        logger.info(f"📏 Extending video duration to {actual_duration:.1f}s to match narration")
                        video_clip = video_clip.with_duration(actual_duration)
                    
                    # Set audio to video
                    final_clip = video_clip.with_audio(audio)
                    logger.info(f"✅ Added voice narration ({actual_duration:.1f}s) to Reel")
                    
                except Exception as audio_error:
                    logger.warning(f"⚠️ Could not add voice narration: {audio_error}")
                    final_clip = video_clip
            
            # Priority 2: Background music (if no voice narration and USE_AUDIO enabled)
            elif USE_AUDIO:
                try:
                    bg_audio_path = get_audio_path()
                    if bg_audio_path and os.path.exists(bg_audio_path):
                        logger.info(f"🎵 Adding background music: {bg_audio_path}")
                        audio = AudioFileClip(bg_audio_path)
                        
                        # Loop or trim audio to match video duration
                        if audio.duration < duration:
                            # Loop audio
                            loops_needed = int(duration / audio.duration) + 1
                            audio = CompositeAudioClip([audio] * loops_needed).subclipped(0, duration)
                        else:
                            # Trim audio
                            audio = audio.subclipped(0, duration)
                        
                        # Set audio to video
                        final_clip = video_clip.with_audio(audio)
                        logger.info(f"✅ Added {duration}s background music to Reel")
                    else:
                        logger.info("ℹ️ No background audio found, creating silent Reel")
                        logger.info("💡 Tip: Add trending music manually via Instagram app for better reach")
                except Exception as audio_error:
                    logger.warning(f"⚠️ Could not add audio: {audio_error}")
                    final_clip = video_clip
            else:
                logger.info("ℹ️ Creating silent Reel (voice narration: disabled, background music: disabled)")
                logger.info("💡 Set USE_VOICE_NARRATION=true or USE_BACKGROUND_AUDIO=true to add audio")
            
            # Export video
            temp_video = tempfile.NamedTemporaryFile(delete=False, suffix='.mp4')
            temp_video.close()
            
            final_clip.write_videofile(
                temp_video.name,
                fps=30,
                codec='libx264',
                audio_codec='aac' if hasattr(final_clip, 'audio') and final_clip.audio else None,
                logger=None,  # Suppress moviepy logs
                preset='ultrafast'  # Faster encoding
            )
            
            logger.info(f"✅ Created video Reel: {temp_video.name}")
            return temp_video.name
            
        except Exception as e:
            logger.error(f"❌ Failed to create video Reel: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return None
    
    def post_to_instagram_direct(self, image_url: str, caption: str, cover_url: Optional[str] = None) -> Dict:
        """
        Post directly to Instagram using Graph API
        
        Args:
            image_url: Public URL of the image
            caption: Instagram caption
            cover_url: Optional public URL of video cover/thumbnail
            
        Returns:
            Result dictionary with success status and details
        """
        try:
            logger.info("📤 Posting to Instagram (direct method)...")

            # Ensure the media URL is reachable and accessible
            def ensure_image_accessible(url: str) -> str:
                """Return a public media URL that can be fetched. Videos are passed through directly."""
                if not url:
                    return url

                # If URL is a video, pass through directly
                if url.lower().endswith(('.mp4', '.mov', '.avi', '.webm')):
                    logger.info(f"✅ Video URL detected, skipping image recompression: {url}")
                    return url

                try:
                    head = requests.head(url, timeout=10, allow_redirects=True)
                except Exception:
                    head = None

                if head is None or head.status_code != 200:
                    logger.warning(f"⚠️ Image URL not reachable (HEAD): {url} - will reupload")
                else:
                    ctype = head.headers.get('Content-Type', '')
                    clen = head.headers.get('Content-Length')
                    if ctype.startswith('video'):
                        logger.info(f"✅ Video Content-Type detected ({ctype}), skipping image recompression")
                        return url
                    elif not ctype.startswith('image'):
                        logger.warning(f"⚠️ Image URL Content-Type not image: {ctype} - will reupload")
                    else:
                        # If content-length exists and is < 8MB, trust it
                        try:
                            if clen and int(clen) < 8 * 1024 * 1024:
                                logger.info("✅ Image URL looks reachable and small enough for Instagram")
                                return url
                        except Exception:
                            pass

                # Download image, recompress/rescale and reupload
                try:
                    from PIL import Image
                    import io
                    
                    r = requests.get(url, timeout=15)
                    r.raise_for_status()
                    img = Image.open(io.BytesIO(r.content)).convert('RGB')
                    # Ensure portrait crop size used previously (fit within 1080x1350)
                    img.thumbnail((1080, 1350), Image.Resampling.LANCZOS)
                    out = io.BytesIO()
                    img.save(out, format='JPEG', quality=90, optimize=True, subsampling=0)
                    out.seek(0)
                    new_url = self.upload_image(out.getvalue())
                    if new_url:
                        logger.info(f"✅ Reuploaded optimized image for Instagram: {new_url}")
                        return new_url
                    else:
                        logger.error("❌ Reupload failed - will fallback to original URL")
                        return url
                except Exception as e:
                    logger.error(f"❌ Could not reupload image: {e}")
                    return url

            final_image_url = ensure_image_accessible(image_url)

            # Attempt to create and publish media with retries and backoff
            create_url = f"https://graph.facebook.com/v21.0/{self.account_id}/media"
            publish_url = f"https://graph.facebook.com/v21.0/{self.account_id}/media_publish"

            # Detect if it's a video (Reel) or image
            is_video = final_image_url.lower().endswith(('.mp4', '.mov', '.avi'))
            media_type = "VIDEO" if is_video else "IMAGE"
            logger.info(f"📹 Detected media type: {media_type}")

            # Single attempt only - no retries to avoid duplicate media objects
            max_attempts = 1
            creation_id = None
            for attempt in range(1, max_attempts + 1):
                try:
                    logger.info(f"🔁 Media creation attempt {attempt} for URL: {final_image_url}")
                    
                    # Different parameters for video vs image
                    if is_video:
                        create_params = {
                            "media_type": "REELS",
                            "video_url": final_image_url,
                            "caption": caption,
                            "access_token": self.access_token
                        }
                        if cover_url:
                            create_params["cover_url"] = cover_url
                            logger.info(f"🖼️ Setting custom cover_url for Instagram Reel: {cover_url}")
                    else:
                        create_params = {
                            "image_url": final_image_url,
                            "caption": caption,
                            "access_token": self.access_token
                        }
                    
                    create_response = requests.post(create_url, params=create_params, timeout=30)
                    if create_response.status_code == 200:
                        creation_id = create_response.json().get('id')
                        logger.info(f"✅ Media object created: {creation_id}")
                        break
                    else:
                        logger.warning(f"⚠️ Create media failed (HTTP {create_response.status_code}): {create_response.text}")
                        # Don't retry - just fail and let the next cycle try again
                        break
                except Exception as e:
                    logger.warning(f"⚠️ Exception creating media (attempt {attempt}): {e}")
                    break

            if not creation_id:
                logger.error("❌ Could not create media object after retries")
                return {'success': False, 'error': 'Failed to create media object after retries'}

            # Wait for Instagram to process the media
            if is_video:
                logger.info("⏳ Polling Reel container status from Meta until processing finishes...")
                status_url = f"https://graph.facebook.com/v21.0/{creation_id}"
                status_params = {
                    "fields": "status_code,status",
                    "access_token": self.access_token
                }
                is_ready = False
                for attempt in range(1, 15):
                    time.sleep(5)
                    try:
                        st_resp = requests.get(status_url, params=status_params, timeout=15)
                        if st_resp.status_code == 200:
                            st_data = st_resp.json()
                            code = st_data.get("status_code")
                            logger.info(f"   [{attempt}/15] Container status: {code} ({st_data.get('status')})")
                            if code == "FINISHED":
                                is_ready = True
                                break
                            elif code == "ERROR":
                                logger.error(f"❌ Container processing error: {st_data}")
                                return {'success': False, 'error': f"Container processing error: {st_data}", 'creation_id': creation_id}
                    except Exception as st_err:
                        logger.warning(f"   Status check error: {st_err}")
                if not is_ready:
                    logger.warning("⚠️ Container did not reach FINISHED, attempting publish anyway...")
            else:
                logger.info("⏳ Waiting 10 seconds for image to process...")
                time.sleep(10)

            # Publish media (single attempt only to avoid duplicates)
            try:
                publish_params = {
                    "creation_id": creation_id,
                    "access_token": self.access_token
                }
                publish_response = requests.post(publish_url, params=publish_params, timeout=30)
                if publish_response.status_code == 200:
                    post_id = publish_response.json().get('id')
                    logger.info(f"🎉 Successfully posted to Instagram: {post_id}")
                    return {
                        'success': True,
                        'post_id': post_id,
                        'instagram_url': f"https://www.instagram.com/p/{post_id}/",
                        'creation_id': creation_id
                    }
                else:
                    logger.warning(f"⚠️ Publish failed (HTTP {publish_response.status_code}): {publish_response.text}")
                    # Check if rate limited
                    error_text = publish_response.text
                    if 'rate limit' in error_text.lower() or '"code":4' in error_text or publish_response.status_code == 403:
                        logger.warning("⚠️ Instagram rate limited - will retry in next cycle")
                    return {'success': False, 'error': error_text, 'creation_id': creation_id}
            except Exception as e:
                logger.warning(f"⚠️ Exception publishing media: {e}")
                return {'success': False, 'error': str(e), 'creation_id': creation_id}

            logger.error("❌ Failed to publish media")
            return {'success': False, 'error': 'Failed to publish media after retries'}

        except Exception as e:
            logger.error(f"❌ Error posting to Instagram: {e}")
            return {'success': False, 'error': str(e)}
    
    def post_article_to_instagram(self, article: Dict) -> bool:
        """
        Complete pipeline: prepare and post article to Instagram
        
        Args:
            article: Article dictionary
            
        Returns:
            True if posted successfully, False otherwise
        """
        try:
            # ✅ SAFETY CHECK: Ensure article_id is present
            if 'article_id' not in article:
                article['article_id'] = generate_article_id(
                    title=article.get('title', ''),
                    url=article.get('url', '')
                )
                logger.info(f"🔖 Generated article_id: {article['article_id']}")
            
            article_title = article.get('title', 'Unknown Article')
            article_id = article.get('article_id')
            article_url = article.get('url', '')
            
            # ✅ CHECK: Skip if already posted (before processing)
            if self.db is not None and self.db.collection is not None:
                existing = self.db.collection.find_one({
                    '$or': [
                        {'article_id': article_id},
                        {'article_url': article_url}
                    ]
                })
                if existing:
                    logger.warning(f"⚠️ Article already posted (ID: {article_id}), skipping...")
                    return False
            
            logger.info(f"\n🚀 Processing article: {article_title}")
            logger.info(f"🔖 Article ID: {article_id}")
            
            # Get image URL
            image_url = self.get_article_image_url(article)
            
            if not image_url:
                logger.warning("⚠️ No image found, skipping article")
                return False
            
            # Add text overlay to image
            logger.info("🎨 Adding text overlay to image...")
            processed_image_result = self.add_text_to_image(
                image_url,
                article.get('title', ''),
                article.get('section', 'News')
            )
            
            # Handle both old string return and new dict return
            if isinstance(processed_image_result, dict):
                processed_image_url = processed_image_result.get('url')
                local_image_path = processed_image_result.get('local_path')
            else:
                # Fallback for old string return
                processed_image_url = processed_image_result
                local_image_path = None
            
            # Option to convert to Reel (currently disabled - enable by setting env var)
            use_reels = (
                bool(getattr(Config, 'USE_INSTAGRAM_REELS', False))
                or os.getenv('USE_INSTAGRAM_REELS', 'false').strip().lower() == 'true'
            )
            allow_image_fallback = (
                bool(getattr(Config, 'ALLOW_IMAGE_FALLBACK', False))
                or os.getenv('ALLOW_IMAGE_FALLBACK', 'false').strip().lower() == 'true'
            )
            video_path = None
            temp_img_path = local_image_path  # Use local file instead of re-downloading
            final_image_url = processed_image_url if processed_image_url else image_url  # Default
            reel_upload_result = None
            
            if use_reels and processed_image_url:
                logger.info("🎬 Converting to Instagram Reel...")
                # Use local image file if available, otherwise download
                # If we don't have local file, try downloading from URL
                if not temp_img_path or not os.path.exists(temp_img_path):
                    if processed_image_url:
                        try:
                            import tempfile
                            logger.info(f"📥 Downloading image from: {processed_image_url}")
                            img_response = requests.get(processed_image_url, timeout=15)
                            if img_response.status_code == 200:
                                temp_img = tempfile.NamedTemporaryFile(delete=False, suffix='.jpg')
                                temp_img.write(img_response.content)
                                temp_img.close()
                                temp_img_path = temp_img.name
                                logger.info(f"✅ Downloaded image to: {temp_img_path}")
                            else:
                                logger.warning(f"⚠️ Failed to download image (HTTP {img_response.status_code}), skipping video creation")
                        except Exception as download_error:
                            logger.error(f"❌ Download exception: {download_error}")
                            temp_img_path = None
                else:
                    logger.info(f"✅ Using local image file: {temp_img_path}")
                
                # Convert to video if we have the image file
                if temp_img_path and os.path.exists(temp_img_path):
                    try:
                        # Generate voice narration BEFORE creating video
                        voice_audio_path = None
                        if USE_VOICE_NARRATION:
                            headline = article.get('title', '')
                            # Generate AI analysis early so we can use it for voice
                            ai_analysis_text = self.generate_ai_analysis(article)
                            voice_audio_path = self.generate_voice_narration(headline, ai_analysis_text)
                        
                        # Convert to video Reel with voice narration
                        logger.info("🎬 Converting image to video Reel with voice narration...")
                        video_path = self.convert_image_to_video_reel(
                            temp_img_path, 
                            duration=7,
                            audio_path=voice_audio_path
                        )
                        
                        # Cleanup voice audio file after video creation
                        if voice_audio_path and os.path.exists(voice_audio_path):
                            try:
                                os.unlink(voice_audio_path)
                            except:
                                pass
                        
                        if video_path:
                            logger.info(f"✅ Created video Reel: {video_path} (size: {os.path.getsize(video_path)} bytes)")
                        else:
                            logger.warning("⚠️ Failed to create Reel (returned None)")
                            video_path = None
                    except Exception as reel_error:
                        logger.error(f"❌ Reel creation exception: {reel_error}", exc_info=True)
                        video_path = None
                else:
                    logger.warning("⚠️ No image file available for video creation")
                    video_path = None
            else:
                logger.info(f"ℹ️ Skipping video creation: use_reels={use_reels}, processed_image_url={bool(processed_image_url)}")
                final_image_url = processed_image_url if processed_image_url else image_url
            
            # Create caption with AI analysis
            caption = self.create_instagram_caption(article)
            
            # Extract AI analysis for YouTube (it's the first part of the caption before hashtags)
            ai_analysis = self.generate_ai_analysis(article)
            
            if use_reels:
                if video_path and os.path.exists(video_path):
                    reel_upload_result = self.upload_reel_resumable(
                        video_path=video_path,
                        caption=caption,
                        cover_url=None,
                        share_to_feed=True,
                    )
                    if reel_upload_result.get('success'):
                        result = reel_upload_result
                    else:
                        logger.warning(
                            f"⚠️ Resumable Reel upload failed ({reel_upload_result.get('error')}), "
                            "trying hosted video fallback..."
                        )
                        video_url = self.upload_video(video_path)
                        if video_url:
                            result = self.post_to_instagram_direct(video_url, caption)
                        else:
                            result = {
                                'success': False,
                                'error': reel_upload_result.get('error') or 'Hosted video upload failed',
                            }
                else:
                    result = {
                        'success': False,
                        'error': 'Reel video creation failed',
                    }
                
                if not result.get('success'):
                    if allow_image_fallback:
                        logger.warning("⚠️ Reel upload failed and ALLOW_IMAGE_FALLBACK=true; falling back to static image")
                        if not final_image_url:
                            final_image_url = processed_image_url if processed_image_url else image_url
                        result = self.post_to_instagram_direct(final_image_url, caption)
                    else:
                        logger.error("Reel upload failed and ALLOW_IMAGE_FALLBACK=false; skipping static image fallback")
            else:
                # Use final_image_url (image) for posting
                if not final_image_url:
                    final_image_url = processed_image_url if processed_image_url else image_url
                result = self.post_to_instagram_direct(final_image_url, caption)
            
            instagram_success = result['success']
            youtube_success = False
            
            # Check if Instagram failure was due to rate limiting (error code 4 or 403)
            instagram_rate_limited = False
            if not instagram_success:
                error_msg = str(result.get('error', ''))
                if 'rate limit' in error_msg.lower() or 'code":4' in error_msg or 'HTTP 403' in error_msg:
                    instagram_rate_limited = True
                    logger.warning("⚠️ Instagram is rate limited - marking article as attempted to prevent re-posting")
                    # Mark article as posted in memory to prevent immediate retry
                    self.posted_articles.add(article.get('url'))
            
            if instagram_success:
                # Mark article as posted in memory
                self.posted_articles.add(article.get('url'))
                
                # Save to database (with safe check)
                try:
                    if self.db is not None:
                        self.db.mark_as_posted(article, result)
                except Exception as db_error:
                    logger.warning(f"⚠️ Could not save to database: {db_error}")
                
                logger.info(f"✅ Article posted to Instagram successfully!")
                logger.info(f"📸 Instagram Post ID: {result.get('post_id')}")
                logger.info(f"🔗 Instagram URL: {result.get('instagram_url')}")
            else:
                logger.warning(f"⚠️ Instagram posting failed: {result.get('error')}")
                logger.info("🎬 Continuing with YouTube Shorts anyway...")
            
            # ALWAYS attempt YouTube if enabled and we have a video (independent of Instagram)
            logger.info(f"🔍 YouTube check: uploader={bool(self.youtube_uploader)}, use_reels={use_reels}, video_path={video_path}, exists={os.path.exists(video_path) if video_path else False}")
            if self.youtube_uploader and use_reels and video_path and os.path.exists(video_path):
                try:
                    logger.info("\n🎬 Uploading to YouTube Shorts...")
                    youtube_result = self.youtube_uploader.create_short_from_article(
                        video_path=video_path,
                        article=article,
                        ai_analysis=ai_analysis  # Pass AI analysis to YouTube
                    )
                    
                    if youtube_result.get('success'):
                        youtube_success = True
                        logger.info(f"✅ YouTube Short uploaded successfully!")
                        logger.info(f"📹 YouTube Video ID: {youtube_result.get('video_id')}")
                        logger.info(f"🔗 YouTube URL: {youtube_result.get('video_url')}")
                        
                        # Save YouTube info to database
                        try:
                            if self.db is not None and self.db.collection is not None:
                                # If Instagram succeeded, update existing record
                                if instagram_success:
                                    self.db.collection.update_one(
                                        {'article_url': article.get('url')},
                                        {'$set': {
                                            'youtube_video_id': youtube_result.get('video_id'),
                                            'youtube_url': youtube_result.get('video_url'),
                                            'youtube_posted_at': datetime.utcnow()
                                        }}
                                    )
                                else:
                                    # If Instagram failed, create new record for YouTube only
                                    self.db.mark_as_posted(article, {
                                        'success': True,
                                        'youtube_video_id': youtube_result.get('video_id'),
                                        'youtube_url': youtube_result.get('video_url'),
                                        'youtube_posted_at': datetime.utcnow()
                                    })
                                    self.posted_articles.add(article.get('url'))
                        except Exception as db_error:
                            logger.warning(f"⚠️ Could not save YouTube info to database: {db_error}")
                    else:
                        logger.warning(f"⚠️ YouTube upload failed: {youtube_result.get('error')}")
                except Exception as yt_error:
                    logger.warning(f"⚠️ YouTube Shorts upload error: {yt_error}")
            
            # ALWAYS attempt Facebook Page if enabled (independent of other platforms)
            facebook_success = False
            if self.facebook_uploader and self.facebook_uploader.is_configured():
                try:
                    logger.info("\n📢 Uploading to Facebook Page (forexyy.com)...")
                    if use_reels and video_path and os.path.exists(video_path):
                        fb_result = self.facebook_uploader.upload_video_from_article(
                            video_path=video_path,
                            article=article,
                            ai_analysis=ai_analysis
                        )
                    elif temp_img_path and os.path.exists(temp_img_path):
                        fb_result = self.facebook_uploader.upload_photo_from_article(
                            image_url_or_path=temp_img_path,
                            caption=caption
                        )
                    else:
                        fb_result = self.facebook_uploader.upload_feed_post(
                            message=caption,
                            link=article.get('url')
                        )
                    
                    if fb_result.get('success'):
                        facebook_success = True
                        logger.info("✅ Facebook Page post created successfully!")
                        logger.info(f"📘 Facebook Post ID: {fb_result.get('post_id')}")
                        logger.info(f"🔗 Facebook URL: {fb_result.get('facebook_url')}")
                        
                        # Save Facebook info to database
                        try:
                            if self.db is not None and self.db.collection is not None:
                                self.db.collection.update_one(
                                    {'article_url': article.get('url')},
                                    {'$set': {
                                        'fb_post_id': fb_result.get('post_id'),
                                        'fb_url': fb_result.get('facebook_url'),
                                        'fb_posted_at': datetime.utcnow()
                                    }},
                                    upsert=True
                                )
                        except Exception as db_error:
                            logger.warning(f"⚠️ Could not save Facebook info to database: {db_error}")
                    else:
                        logger.warning(f"⚠️ Facebook upload failed: {fb_result.get('error')}")
                except Exception as fb_error:
                    logger.warning(f"⚠️ Facebook Page upload error: {fb_error}")
            
            # Cleanup temporary files
            try:
                if video_path and os.path.exists(video_path):
                    os.unlink(video_path)
                if temp_img_path and os.path.exists(temp_img_path):
                    os.unlink(temp_img_path)
            except Exception as cleanup_error:
                logger.warning(f"⚠️ Cleanup error: {cleanup_error}")
            
            # Consider success if any platform succeeded
            if instagram_success or youtube_success or facebook_success:
                successful_platforms = []
                if instagram_success: successful_platforms.append("Instagram")
                if youtube_success: successful_platforms.append("YouTube")
                if facebook_success: successful_platforms.append("Facebook")
                logger.info(f"🎉 Multi-platform success: Posted to {', '.join(successful_platforms)}!")
                return True
            else:
                logger.error(f"❌ All platforms failed")
                
                # CRITICAL FIX: Mark article as attempted to prevent infinite retry loop
                # This prevents the same article from being retried in the next cycle
                logger.warning("⚠️ Marking article as attempted to prevent re-posting in next cycle")
                self.posted_articles.add(article.get('url'))
                
                # Also save to database with failure flag
                try:
                    if self.db is not None:
                        self.db.mark_as_posted(article, {
                            'success': False,
                            'error': 'All platforms failed (quota/rate limits)',
                            'attempted_at': datetime.utcnow(),
                            'instagram_rate_limited': instagram_rate_limited,
                            'platforms_attempted': ['instagram', 'youtube', 'facebook']
                        })
                        logger.info("✅ Article marked as attempted in database")
                except Exception as db_error:
                    logger.warning(f"⚠️ Could not save failure to database: {db_error}")
                
                return False
                
        except Exception as e:
            logger.error(f"❌ Error in post pipeline: {e}")
            return False

    def is_reel_already_posted(self, headline: str, article_url: Optional[str] = None) -> bool:
        """
        Check whether this reel has EVER been posted in qpost.reels OR backinsta.posted_articles.
        Returns True if a duplicate exists.
        """
        if not headline:
            return False

        try:
            norm_headline = re.sub(r'[^a-zA-Z0-9]', '', headline.lower().strip())
            if not norm_headline:
                return False

            # 1. Check in qpost.reels where status == "posted"
            if self.db is not None and self.db.client is not None:
                qpost_db = self.db.client.qpost
                escaped = re.escape(headline.strip())
                existing_posted = qpost_db.reels.find_one({
                    "status": "posted",
                    "headline": {"$regex": f"^{escaped}$", "$options": "i"}
                })
                if existing_posted:
                    logger.warning(f"🚫 Reel already posted in qpost.reels (ID: {existing_posted.get('_id')}): {headline[:50]}")
                    return True

                # Normalized scan of posted reels in qpost
                for doc in qpost_db.reels.find({"status": "posted"}, {"headline": 1}):
                    h = doc.get("headline", "")
                    if re.sub(r'[^a-zA-Z0-9]', '', h.lower().strip()) == norm_headline:
                        logger.warning(f"🚫 Reel normalized headline already posted in qpost.reels: {headline[:50]}")
                        return True

            # 2. Check in backinsta.posted_articles
            if self.db is not None and self.db.collection is not None:
                if self.db.is_already_posted(article_url=article_url, article_title=headline):
                    logger.warning(f"🚫 Reel already posted in backinsta.posted_articles: {headline[:50]}")
                    return True

                for doc in self.db.collection.find({}, {"article_title": 1, "title": 1}):
                    t = doc.get("article_title") or doc.get("title") or ""
                    if t and re.sub(r'[^a-zA-Z0-9]', '', t.lower().strip()) == norm_headline:
                        logger.warning(f"🚫 Reel title matches backinsta.posted_articles: {headline[:50]}")
                        return True

        except Exception as e:
            logger.warning(f"⚠️ Error checking duplicate reel: {e}")

        return False

    def get_pending_reel_from_mongodb(self) -> Optional[Dict]:
        """
        Fetch the oldest pending pre-generated reel from MongoDB (qpost.reels)
        and atomically mark it as 'processing' to prevent duplicate execution across workers/restarts.
        Recovers stale 'processing' records older than Config.REEL_STALE_PROCESSING_MINUTES,
        and supports inline video_data, GridFS fallback, or local video_path.

        Returns:
            Dict representing the pending reel or None if none available
        """
        try:
            if self.db is not None and self.db.client is not None:
                qpost_db = self.db.client.qpost
                now = datetime.utcnow()
                stale_cutoff = now - timedelta(minutes=Config.REEL_STALE_PROCESSING_MINUTES)
                max_retries = Config.REEL_MAX_RETRIES

                # Recover stale 'processing' documents atomically before claiming
                try:
                    stale_time_filter = {
                        "$or": [
                            {"processing_started_at": {"$lt": stale_cutoff}},
                            {"processing_started_at": {"$exists": False}, "updated_at": {"$lt": stale_cutoff}},
                            {"processing_started_at": {"$exists": False}, "updated_at": {"$exists": False}},
                        ]
                    }
                    qpost_db.reels.update_many(
                        {
                            "status": "processing",
                            "$and": [
                                stale_time_filter,
                                {
                                    "$or": [
                                        {"retry_count": {"$exists": False}},
                                        {"retry_count": {"$lt": max_retries}},
                                    ]
                                },
                            ],
                        },
                        {
                            "$set": {
                                "status": "pending",
                                "processing_started_at": None,
                                "updated_at": now,
                                "last_error": f"Recovered from stale processing state (>{Config.REEL_STALE_PROCESSING_MINUTES}m)",
                            }
                        },
                    )
                    qpost_db.reels.update_many(
                        {
                            "status": "processing",
                            "$and": [
                                stale_time_filter,
                                {"retry_count": {"$gte": max_retries}},
                            ],
                        },
                        {
                            "$set": {
                                "status": "failed",
                                "processing_started_at": None,
                                "failed_at": now,
                                "updated_at": now,
                                "error_message": f"Exceeded max retries ({max_retries}) after stale processing",
                                "last_error": f"Exceeded max retries ({max_retries}) after stale processing",
                            }
                        },
                    )
                except Exception as stale_err:
                    logger.warning(f"⚠️ Stale reel recovery check failed: {stale_err}")

                claim_query = {
                    "status": "pending",
                    "$or": [
                        {"retry_count": {"$exists": False}},
                        {"retry_count": {"$lt": max_retries}}
                    ]
                }

                while True:
                    reel = qpost_db.reels.find_one_and_update(
                        claim_query,
                        {
                            "$set": {
                                "status": "processing",
                                "processing_started_at": datetime.utcnow()
                            }
                        },
                        sort=[("created_at", 1)],
                        return_document=ReturnDocument.AFTER
                    )
                    if not reel:
                        return None

                    headline = reel.get('headline', '')
                    article_url = reel.get('article_url')

                    # Deduplication guard: allow docs with partial platform IDs from earlier partial runs unless status == 'posted'
                    platform_ids = reel.get('platform_ids') or {}
                    has_partial_ids = any([
                        reel.get('instagram_post_id'),
                        reel.get('youtube_video_id'),
                        reel.get('fb_post_id'),
                        platform_ids.get('instagram'),
                        platform_ids.get('youtube'),
                        platform_ids.get('facebook')
                    ])

                    if reel.get('status') == 'posted' or (not has_partial_ids and self.is_reel_already_posted(headline, article_url)):
                        logger.warning(f"🚫 Reel '{headline[:50]}' was ALREADY posted in history! Marking duplicate_skipped.")
                        qpost_db.reels.update_one(
                            {"_id": reel["_id"]},
                            {
                                "$set": {
                                    "status": "duplicate_skipped",
                                    "skipped_at": datetime.utcnow(),
                                    "processing_started_at": None,
                                    "error": "Duplicate of previously posted reel"
                                }
                            }
                        )
                        continue

                    # Payload resolution: inline video_data -> GridFS -> local video_path
                    video_data = reel.get("video_data")
                    if not video_data:
                        gridfs_id = reel.get("gridfs_id") or reel.get("gridfs_file_id") or reel.get("video_file_id")
                        if gridfs_id is not None:
                            try:
                                resolved_gridfs_id = ObjectId(gridfs_id) if isinstance(gridfs_id, str) and ObjectId.is_valid(gridfs_id) else gridfs_id
                                fs = gridfs.GridFS(qpost_db)
                                grid_out = fs.get(resolved_gridfs_id)
                                video_data = grid_out.read()
                                reel["video_data"] = video_data
                            except Exception as gfs_err:
                                logger.warning(f"⚠️ Failed to load GridFS payload {gridfs_id}: {gfs_err}")

                    local_video_path = reel.get("video_path")
                    has_local_video = bool(local_video_path and os.path.exists(local_video_path))

                    if not video_data and not has_local_video:
                        logger.warning(f"⚠️ Pre-generated reel missing video payload, marking failed: {headline[:50]}")
                        qpost_db.reels.update_one(
                            {"_id": reel["_id"]},
                            {
                                "$set": {
                                    "status": "failed",
                                    "processing_started_at": None,
                                    "failed_at": datetime.utcnow(),
                                    "error": "Missing video payload",
                                    "error_message": "Missing video payload",
                                    "last_error": "Missing video payload"
                                }
                            }
                        )
                        continue

                    if "_id" in reel:
                        reel["id"] = str(reel["_id"])
                    logger.info(f"🎬 Found and locked pre-generated reel in MongoDB: {headline[:50]}")
                    return reel
        except Exception as e:
            logger.warning(f"⚠️ Could not check for pending reels in MongoDB: {e}")
        return None

    def post_pending_reel_from_mongodb(self, reel: Dict) -> bool:
        """
        Post a pre-generated reel from MongoDB (qpost.reels) across Instagram, YouTube Shorts, and Facebook Page
        with per-platform idempotency, resumable Reels upload, and guaranteed state transition.

        Args:
            reel: MongoDB document from qpost.reels

        Returns:
            bool: True if all enabled platforms succeeded
        """
        reel_id = reel.get('_id') if isinstance(reel, dict) else None
        qpost_db = None
        try:
            if self.db is not None and getattr(self.db, 'client', None) is not None:
                qpost_db = self.db.client.qpost
        except Exception:
            qpost_db = None

        temp_video_file = None
        temp_thumb_file = None
        finalized = False

        def _persist_platform_success(platform: str, top_field: str, platform_id: Any) -> None:
            if qpost_db is None or reel_id is None:
                return
            try:
                qpost_db.reels.update_one(
                    {'_id': reel_id},
                    {
                        '$set': {
                            top_field: platform_id,
                            f'platform_ids.{platform}': platform_id,
                            f'platform_status.{platform}': 'posted',
                            'updated_at': datetime.utcnow()
                        }
                    }
                )
            except Exception as p_err:
                logger.warning(f"⚠️ Could not persist {platform} platform ID: {p_err}")

        def _record_failure(err_msg: str) -> None:
            nonlocal finalized
            if finalized or qpost_db is None or reel_id is None:
                return
            finalized = True
            try:
                current_retries = int(reel.get('retry_count', 0) or 0)
                next_retry = current_retries + 1
                now = datetime.utcnow()
                if next_retry < Config.REEL_MAX_RETRIES:
                    qpost_db.reels.update_one(
                        {'_id': reel_id},
                        {
                            '$set': {
                                'status': 'pending',
                                'retry_count': next_retry,
                                'processing_started_at': None,
                                'updated_at': now,
                                'error_message': err_msg,
                                'last_error': err_msg
                            }
                        }
                    )
                else:
                    qpost_db.reels.update_one(
                        {'_id': reel_id},
                        {
                            '$set': {
                                'status': 'failed',
                                'retry_count': next_retry,
                                'processing_started_at': None,
                                'failed_at': now,
                                'updated_at': now,
                                'error_message': err_msg,
                                'last_error': err_msg
                            }
                        }
                    )
            except Exception as f_err:
                logger.warning(f"⚠️ Could not update failure state in qpost.reels: {f_err}")

        try:
            headline = reel.get('headline', 'News Update')
            caption = reel.get('caption', '')
            article_url = reel.get('article_url', '')
            ai_analysis = reel.get('ai_analysis', '')
            video_data = reel.get('video_data')

            logger.info(f"\n🚀 Processing pre-generated reel from MongoDB: {headline[:60]}...")

            platform_ids = dict(reel.get('platform_ids') or {})
            existing_ig_id = reel.get('instagram_post_id') or platform_ids.get('instagram')
            existing_yt_id = reel.get('youtube_video_id') or platform_ids.get('youtube')
            existing_fb_id = reel.get('fb_post_id') or platform_ids.get('facebook')
            has_partial_ids = bool(existing_ig_id or existing_yt_id or existing_fb_id)

            # Secondary deduplication check (do not block partial retries)
            if not has_partial_ids and self.is_reel_already_posted(headline, article_url):
                logger.error(f"🚫 Secondary check: Reel '{headline[:50]}' was already posted previously! Aborting post.")
                if qpost_db is not None and reel_id is not None:
                    try:
                        qpost_db.reels.update_one(
                            {"_id": reel_id},
                            {"$set": {"status": "duplicate_skipped", "processing_started_at": None, "skipped_at": datetime.utcnow()}}
                        )
                        finalized = True
                    except Exception:
                        pass
                return False

            # Resolve video payload if needed (inline -> GridFS -> local path)
            if not video_data:
                gridfs_id = reel.get("gridfs_id") or reel.get("gridfs_file_id") or reel.get("video_file_id")
                if gridfs_id is not None and qpost_db is not None:
                    try:
                        resolved_gridfs_id = ObjectId(gridfs_id) if isinstance(gridfs_id, str) and ObjectId.is_valid(gridfs_id) else gridfs_id
                        fs = gridfs.GridFS(qpost_db)
                        video_data = fs.get(resolved_gridfs_id).read()
                    except Exception as gfs_err:
                        logger.warning(f"⚠️ GridFS read failed in post_pending_reel: {gfs_err}")

            provided_video_path = reel.get('video_path')
            if provided_video_path and os.path.exists(provided_video_path):
                video_path = provided_video_path
            elif video_data:
                temp_video = tempfile.NamedTemporaryFile(delete=False, suffix='.mp4')
                temp_video.write(video_data)
                temp_video.close()
                temp_video_file = temp_video.name
                video_path = temp_video.name
            else:
                logger.error("❌ Pre-generated reel has no video_data or valid video_path")
                _record_failure("Missing video payload")
                return False

            # Prepare thumbnail/cover for all platforms
            thumbnail_data = reel.get('thumbnail_data')
            thumbnail_path = reel.get('thumbnail_path')
            cover_url = reel.get('cover_url')
            local_thumbnail_path = None

            if thumbnail_path and os.path.exists(thumbnail_path):
                local_thumbnail_path = thumbnail_path
            elif thumbnail_data:
                try:
                    temp_thumb = tempfile.NamedTemporaryFile(delete=False, suffix='.jpg')
                    temp_thumb.write(thumbnail_data)
                    temp_thumb.close()
                    temp_thumb_file = temp_thumb.name
                    local_thumbnail_path = temp_thumb.name
                    logger.info(f"🖼️ Wrote thumbnail_data to temporary file: {local_thumbnail_path}")
                except Exception as t_err:
                    logger.warning(f"⚠️ Could not dump thumbnail_data to temp file: {t_err}")

            if not cover_url and not existing_ig_id:
                if thumbnail_data:
                    logger.info("📤 Hosting thumbnail_data for Instagram cover_url...")
                    cover_url = self.upload_image(thumbnail_data)
                elif local_thumbnail_path and os.path.exists(local_thumbnail_path):
                    logger.info(f"📤 Hosting local thumbnail {local_thumbnail_path} for Instagram cover_url...")
                    try:
                        with open(local_thumbnail_path, "rb") as tf:
                            cover_url = self.upload_image(tf.read())
                    except Exception as tf_err:
                        logger.warning(f"⚠️ Could not upload local thumbnail to image host: {tf_err}")

            errors = []

            # 1. Instagram Post (idempotent + resumable primary + hosted fallback)
            instagram_success = bool(existing_ig_id)
            ig_post_id = existing_ig_id
            if instagram_success:
                logger.info(f"⏭️ Skipping Instagram upload; already posted (ID: {existing_ig_id})")
            else:
                ig_res = {'success': False}
                try:
                    logger.info("📤 Posting pre-generated reel to Instagram via resumable upload...")
                    ig_res = self.upload_reel_resumable(
                        video_path=video_path,
                        caption=caption,
                        cover_url=cover_url,
                        share_to_feed=True
                    )
                    if not ig_res.get('success'):
                        logger.warning(f"⚠️ Resumable reel upload failed ({ig_res.get('error')}); trying hosted video fallback...")
                        video_url = self.upload_video(video_path)
                        if video_url:
                            ig_res = self.post_to_instagram_direct(video_url, caption, cover_url=cover_url)
                        else:
                            ig_res = {'success': False, 'error': ig_res.get('error') or 'Hosted video upload fallback failed'}
                except Exception as ig_err:
                    logger.warning(f"⚠️ Instagram posting exception: {ig_err}")
                    ig_res = {'success': False, 'error': str(ig_err)}

                instagram_success = bool(ig_res.get('success', False))
                if instagram_success:
                    ig_post_id = ig_res.get('post_id') or ig_res.get('media_id')
                    logger.info(f"✅ Instagram Reel posted! ID: {ig_post_id}")
                    _persist_platform_success('instagram', 'instagram_post_id', ig_post_id)
                else:
                    errors.append(f"Instagram: {ig_res.get('error', 'unknown error')}")

            # 2. YouTube Shorts Post (if enabled)
            yt_enabled = bool(self.youtube_uploader)
            youtube_success = bool(existing_yt_id) if yt_enabled else True
            yt_video_id = existing_yt_id
            if yt_enabled:
                if existing_yt_id:
                    logger.info(f"⏭️ Skipping YouTube upload; already posted (ID: {existing_yt_id})")
                else:
                    try:
                        logger.info("🎬 Uploading pre-generated reel to YouTube Shorts...")
                        article_data = {
                            'title': headline,
                            'url': article_url,
                            'caption': caption,
                            'abstract': ai_analysis
                        }
                        yt_res = self.youtube_uploader.create_short_from_article(
                            video_path=video_path,
                            article=article_data,
                            ai_analysis=ai_analysis,
                            thumbnail_path=local_thumbnail_path
                        )
                        youtube_success = bool(yt_res.get('success', False))
                        if youtube_success:
                            yt_video_id = yt_res.get('video_id')
                            logger.info(f"✅ YouTube Short uploaded! ID: {yt_video_id}")
                            _persist_platform_success('youtube', 'youtube_video_id', yt_video_id)
                        else:
                            errors.append(f"YouTube: {yt_res.get('error', 'upload failed')}")
                    except Exception as yt_err:
                        logger.warning(f"⚠️ YouTube upload exception: {yt_err}")
                        youtube_success = False
                        errors.append(f"YouTube: {yt_err}")

            # 3. Facebook Page Post (if enabled)
            fb_enabled = bool(self.facebook_uploader and self.facebook_uploader.is_configured())
            facebook_success = bool(existing_fb_id) if fb_enabled else True
            fb_post_id = existing_fb_id
            if fb_enabled:
                if existing_fb_id:
                    logger.info(f"⏭️ Skipping Facebook upload; already posted (ID: {existing_fb_id})")
                else:
                    try:
                        logger.info("📢 Uploading pre-generated reel to Facebook Page...")
                        article_data = {
                            'title': headline,
                            'url': article_url,
                            'caption': caption,
                            'abstract': ai_analysis
                        }
                        fb_res = self.facebook_uploader.upload_video_from_article(
                            video_path=video_path,
                            article=article_data,
                            ai_analysis=ai_analysis,
                            thumbnail_path=local_thumbnail_path
                        )
                        facebook_success = bool(fb_res.get('success', False))
                        if facebook_success:
                            fb_post_id = fb_res.get('post_id')
                            logger.info(f"✅ Facebook Page Reel uploaded! ID: {fb_post_id}")
                            _persist_platform_success('facebook', 'fb_post_id', fb_post_id)
                        else:
                            errors.append(f"Facebook: {fb_res.get('error', 'upload failed')}")
                    except Exception as fb_err:
                        logger.warning(f"⚠️ Facebook upload exception: {fb_err}")
                        facebook_success = False
                        errors.append(f"Facebook: {fb_err}")

            all_succeeded = instagram_success and youtube_success and facebook_success
            if all_succeeded:
                logger.info("🎉 Pre-generated reel posted successfully to all enabled platforms!")
                now = datetime.utcnow()
                if qpost_db is not None and reel_id is not None:
                    try:
                        final_platform_ids = dict(platform_ids)
                        final_platform_status = dict(reel.get('platform_status') or {})
                        if ig_post_id:
                            final_platform_ids['instagram'] = ig_post_id
                            final_platform_status['instagram'] = 'posted'
                        if yt_video_id:
                            final_platform_ids['youtube'] = yt_video_id
                            final_platform_status['youtube'] = 'posted'
                        if fb_post_id:
                            final_platform_ids['facebook'] = fb_post_id
                            final_platform_status['facebook'] = 'posted'

                        qpost_db.reels.update_one(
                            {'_id': reel_id},
                            {
                                '$set': {
                                    'status': 'posted',
                                    'posted_at': now,
                                    'processing_started_at': None,
                                    'error_message': None,
                                    'last_error': None,
                                    'instagram_post_id': ig_post_id,
                                    'youtube_video_id': yt_video_id,
                                    'fb_post_id': fb_post_id,
                                    'platform_ids': final_platform_ids,
                                    'platform_status': final_platform_status
                                },
                                '$unset': {
                                    'video_data': '',
                                    'thumbnail_data': ''
                                }
                            }
                        )
                        finalized = True
                    except Exception as qp_err:
                        logger.warning(f"⚠️ Could not update qpost.reels status: {qp_err}")

                try:
                    if self.db is not None:
                        self.db.mark_as_posted(
                            {'title': headline, 'url': article_url, 'section': reel.get('section', 'news')},
                            {
                                'post_id': ig_post_id,
                                'youtube_video_id': yt_video_id,
                                'fb_post_id': fb_post_id
                            }
                        )
                except Exception as bi_err:
                    logger.warning(f"⚠️ Could not save to backinsta.posted_articles: {bi_err}")

                return True
            else:
                err_summary = "; ".join(errors) if errors else "One or more enabled platforms failed"
                logger.error(f"❌ Incomplete reel posting ({err_summary})")
                _record_failure(err_summary)
                return False

        except Exception as e:
            logger.error(f"❌ Error in post_pending_reel_from_mongodb: {e}")
            import traceback
            traceback.print_exc()
            _record_failure(str(e))
            return False
        finally:
            try:
                if temp_video_file and os.path.exists(temp_video_file):
                    os.unlink(temp_video_file)
                if temp_thumb_file and os.path.exists(temp_thumb_file):
                    os.unlink(temp_thumb_file)
            except Exception:
                pass
            if not finalized:
                _record_failure("Unexpected exit before completion")
    
    def run_posting_cycle(self, section: str = 'home', max_posts: int = 3):
        """
        Run a complete posting cycle
        
        Args:
            section: News section to fetch from
            max_posts: Maximum number of posts to create in this cycle
        """
        logger.info(f"\n{'='*60}")
        logger.info(f"🔄 Starting posting cycle for section: {section}")
        logger.info(f"{'='*60}\n")
        
        # Fetch latest articles
        articles = self.fetch_latest_news(section=section, limit=10)
        
        if not articles:
            logger.warning("⚠️ No articles found to post")
            return
        
        # Post articles (up to max_posts)
        posts_created = 0
        
        for article in articles[:max_posts]:
            if posts_created >= max_posts:
                break
            
            success = self.post_article_to_instagram(article)
            
            if success:
                posts_created += 1
                # Wait between posts to avoid rate limiting
                if posts_created < max_posts:
                    wait_time = Config.POST_INTERVAL_SECONDS
                    logger.info(f"⏳ Waiting {wait_time} seconds before next post...")
                    time.sleep(wait_time)
        
        logger.info(f"\n{'='*60}")
        logger.info(f"✅ Posting cycle complete: {posts_created}/{max_posts} posts created")
        
        # Print stats if database available
        if self.db:
            stats = self.db.get_stats()
            logger.info(f"📊 Total posts in database: {stats.get('total_posts', 0)}")
            sections = stats.get('sections', {})
            if sections:
                logger.info("📈 Posts by section:")
                for section, count in sections.items():
                    logger.info(f"   - {section}: {count}")
        
        logger.info(f"{'='*60}\n")


def main():
    """Main entry point"""
    logger.info("🚀 BackInsta - News to Instagram Automation")
    logger.info("=" * 60)
    
    # Print and validate configuration
    Config.print_config()
    
    errors = Config.validate()
    if errors:
        logger.error("\n❌ Configuration Errors:")
        for error in errors:
            logger.error(f"   - {error}")
        logger.error("\nPlease fix configuration in .env file")
        sys.exit(1)
    
    logger.info("✅ Configuration valid\n")
    
    # Initialize pipeline
    pipeline = NewsToInstagramPipeline()
    
    # Run immediate test
    logger.info("📋 Running initial test posting cycle...")
    pipeline.run_posting_cycle(section='technology', max_posts=Config.MAX_POSTS_PER_CYCLE)
    
    # Schedule regular posts
    logger.info("\n⏰ Setting up scheduled posting...")
    
    # Schedule based on configuration
    schedule.every(Config.SCHEDULE_HOME_HOURS).hours.do(
        pipeline.run_posting_cycle, 
        section='home', 
        max_posts=Config.MAX_POSTS_PER_CYCLE
    )
    schedule.every(Config.SCHEDULE_TECH_HOURS).hours.do(
        pipeline.run_posting_cycle, 
        section='technology', 
        max_posts=Config.MAX_POSTS_PER_CYCLE
    )
    schedule.every(Config.SCHEDULE_BUSINESS_HOURS).hours.do(
        pipeline.run_posting_cycle, 
        section='business', 
        max_posts=Config.MAX_POSTS_PER_CYCLE
    )
    
    logger.info("✅ Scheduler configured!")
    logger.info("📅 Schedule:")
    logger.info(f"   - Home section: Every {Config.SCHEDULE_HOME_HOURS} hours ({Config.MAX_POSTS_PER_CYCLE} posts)")
    logger.info(f"   - Technology: Every {Config.SCHEDULE_TECH_HOURS} hours ({Config.MAX_POSTS_PER_CYCLE} posts)")
    logger.info(f"   - Business: Every {Config.SCHEDULE_BUSINESS_HOURS} hours ({Config.MAX_POSTS_PER_CYCLE} posts)")
    
    # Run scheduler
    logger.info("\n🔄 Starting scheduler loop...")
    try:
        while True:
            schedule.run_pending()
            time.sleep(60)  # Check every minute
    except KeyboardInterrupt:
        logger.info("\n\n👋 Shutting down gracefully...")
        if pipeline.db:
            pipeline.db.close()
        logger.info("✅ Goodbye!")
        sys.exit(0)


if __name__ == '__main__':
    main()
