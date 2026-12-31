import os
from google.cloud import vision
from PIL import Image
import io
import logging
import re
from difflib import SequenceMatcher
import ollama
from google.api_core import exceptions as google_exceptions
from .reading_order import text_in_reading_order

class TextExtractionError(Exception):
    """Raised when text extraction fails. The message is safe to show to users."""

class TextExtractionService:
    def __init__(self):
        # Initialize Google Cloud Vision client
        # Supports multiple authentication methods:
        # 1. Application Default Credentials (gcloud auth application-default login)
        # 2. Service Account Key (GOOGLE_APPLICATION_CREDENTIALS env var)
        # 3. API Key (GOOGLE_CLOUD_API_KEY env var)
        try:
            # Check if API key is provided
            api_key = os.environ.get('GOOGLE_CLOUD_API_KEY')
            if api_key:
                # Use API key authentication
                from google.cloud.vision_v1.services.image_annotator import ImageAnnotatorClient
                from google.api_core import client_options
                
                client_options_obj = client_options.ClientOptions(api_key=api_key)
                self.client = ImageAnnotatorClient(client_options=client_options_obj)
            else:
                # Use default authentication (ADC or service account)
                self.client = vision.ImageAnnotatorClient()
            
            self.enabled = True
        except Exception as e:
            logging.warning(f"Google Cloud Vision not configured: {e}")
            self.enabled = False
        
        # Initialize Ollama for text cleaning
        self.ollama_enabled = True
        try:
            ollama.list()
        except Exception as e:
            logging.warning(f"Ollama not available for text cleaning: {e}")
            self.ollama_enabled = False
    
    def extract_text_from_image(self, image_path):
        """
        Extract text from an image using Google Cloud Vision API
        
        Args:
            image_path (str): Path to the image file
            
        Returns:
            tuple: (extracted_text, confidence_score)

        Raises:
            TextExtractionError: If Google Cloud Vision can't be used or fails
        """
        if not self.enabled:
            raise TextExtractionError(
                'Google Cloud Vision is not set up. Add your Google credentials and restart the app.'
            )
        
        try:
            # Read and process the image
            with io.open(image_path, 'rb') as image_file:
                content = image_file.read()
            
            image = vision.Image(content=content)
            
            # Perform text detection using batch annotation
            features = [vision.Feature(type_=vision.Feature.Type.TEXT_DETECTION)]
            request = vision.AnnotateImageRequest(image=image, features=features)
            
            response = self.client.batch_annotate_images(requests=[request])
            annotations = response.responses[0]
            
            if annotations.error.message:
                raise Exception(f'API Error: {annotations.error.message}')
            
            if not annotations.text_annotations:
                return "No text found in image", 0.0
            
            # Get the full text (first annotation contains all text)
            full_text = annotations.text_annotations[0].description
            # Google often mixes up the order of handwritten lines, so rebuild it from the word positions
            full_text = text_in_reading_order(annotations.full_text_annotation) or full_text
            confidence = 0.95  # Default confidence for text detection
            
            # Use LLaMA3 for text cleaning if available, otherwise use basic formatting
            if self.ollama_enabled:
                formatted_text = self.clean_text_with_llama(full_text)
            else:
                formatted_text = self.format_to_sentences(full_text)
            
            return formatted_text, confidence
            
        except Exception as e:
            logging.error(f"Error extracting text from image: {e}")
            if self._is_credentials_error(e):
                raise TextExtractionError(
                    'Google Cloud Vision rejected the API key or credentials. '
                    'Check them, and check that the Vision API is enabled for your project.'
                ) from e
            raise TextExtractionError(
                'Google Cloud Vision could not process the image. Please try again.'
            ) from e

    @staticmethod
    def _is_credentials_error(error):
        """Return True if Google refused the request because of the key or credentials"""
        if isinstance(error, (google_exceptions.Unauthenticated, google_exceptions.PermissionDenied)):
            return True
        # An invalid API key comes back as a generic 400 error
        return isinstance(error, google_exceptions.InvalidArgument) and 'API key' in str(error)
    
    def clean_text_with_llama(self, text: str) -> str:
        """
        Use LLaMA3 to correct misread words, without rewriting the note
        
        LLaMA3 only lists the words it thinks are wrong. The lines themselves are never
        replaced, so it can't add, drop or reword anything.
        
        Args:
            text (str): Raw extracted text from OCR
            
        Returns:
            str: The same lines with misread words corrected
        """
        if not text or not text.strip() or not self.ollama_enabled:
            return self.format_to_sentences(text)
        
        lines = [line.strip() for line in text.split('\n') if line.strip()]
        numbered_lines = '\n'.join(f"{number}. {line}" for number, line in enumerate(lines, 1))
        
        try:
            prompt = f"""Below are numbered lines of text that a computer read from a handwritten note. Some letters were misread, so a few words are wrong.

List only the words that are clearly misread, one per line, in this format:
line number | wrong word | correct word

Use the rest of the note to work out what was meant. Leave out names, abbreviations, numbers and words you are not sure about. If nothing is wrong, reply NONE. Do not explain anything.

{numbered_lines}"""

            response = ollama.chat(
                model="llama3",
                messages=[
                    {
                        'role': 'user',
                        'content': prompt
                    }
                ],
                options={'temperature': 0}
            )
            
            for reply_line in response['message']['content'].split('\n'):
                match = re.match(r'\W*(?:line )?(\d+)\W*\|\s*(\S+)\s*\|\s*(\S+)\s*\|?\s*$', reply_line, re.IGNORECASE)
                if match and 1 <= int(match[1]) <= len(lines):
                    index = int(match[1]) - 1
                    lines[index] = self._correct_word(lines[index], match[2], match[3])
            
        except Exception as e:
            logging.error(f"Error cleaning text with LLaMA3: {e}")
        
        return '\n'.join(lines)
    
    @staticmethod
    def _correct_word(line: str, wrong: str, correct: str) -> str:
        """Replace a misread word in a line, but only if the correction is close to what was read"""
        wrong = re.sub(r"^[^\w']+|[^\w']+$", '', wrong)
        correct = re.sub(r"^[^\w']+|[^\w']+$", '', correct)
        
        # Short words and numbers are too easy to get wrong
        if len(wrong) < 4 or not correct or re.search(r'\d', wrong + correct):
            return line
        if SequenceMatcher(None, wrong.lower(), correct.lower()).ratio() < 0.7:
            return line
        
        return re.sub(rf"(?<![\w']){re.escape(wrong)}(?![\w'])", lambda _: correct, line, flags=re.IGNORECASE)
    
    def format_to_sentences(self, text: str) -> str:
        """
        Convert extracted text to proper sentence form
        
        Args:
            text (str): Raw extracted text
            
        Returns:
            str: Formatted text in sentence form
        """
        if not text or not text.strip():
            return ""
        
        # Clean up the text
        text = text.strip()
        
        # Split by newlines and clean each line
        lines = [line.strip() for line in text.split('\n') if line.strip()]
        
        # Join lines with spaces and handle punctuation
        combined_text = ' '.join(lines)
        
        # Fix common OCR issues
        combined_text = combined_text.replace('  ', ' ')  # Remove double spaces
        combined_text = combined_text.replace(' .', '.')  # Fix spaced periods
        combined_text = combined_text.replace(' ,', ',')  # Fix spaced commas
        
        # Ensure proper sentence ending
        if combined_text and not combined_text[-1] in '.!?':
            combined_text += '.'
        
        # Capitalize first letter
        if combined_text:
            combined_text = combined_text[0].upper() + combined_text[1:]
        
        return combined_text
    
    def preprocess_image(self, image_path, output_path=None):
        """
        Preprocess image for better text extraction
        
        Args:
            image_path (str): Path to the input image
            output_path (str): Path to save preprocessed image (optional)
            
        Returns:
            str: Path to the preprocessed image
        """
        try:
            # Open and preprocess the image
            with Image.open(image_path) as img:
                # Convert to RGB if necessary
                if img.mode != 'RGB':
                    img = img.convert('RGB')
                
                # Enhance contrast and sharpness if needed
                # For now, just save as is - can add more preprocessing later
                
                if output_path:
                    img.save(output_path, 'JPEG', quality=95)
                    return output_path
                else:
                    # Save with _processed suffix
                    base, ext = os.path.splitext(image_path)
                    processed_path = f"{base}_processed{ext}"
                    img.save(processed_path, 'JPEG', quality=95)
                    return processed_path
                    
        except Exception as e:
            logging.error(f"Error preprocessing image: {e}")
            return image_path  # Return original path if preprocessing fails
