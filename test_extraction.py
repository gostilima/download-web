import os
import sys
from downloader import WebsiteDownloader

def test_download(url):
    output_dir = "test_output"
    print(f"Testing download of: {url}")
    
    try:
        downloader = WebsiteDownloader(url, output_dir)
        success = downloader.process()
        
        if success:
            index_path = os.path.join(output_dir, 'index.html')
            if os.path.exists(index_path):
                size = os.path.getsize(index_path)
                print(f"✅ Success! Generated index.html ({size} bytes)")
                
                # Check for styles and scripts
                with open(index_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                
                styles_count = content.count('<style')
                scripts_count = content.count('<script')
                images_count = content.count('<img')
                
                print(f"   - Styles: {styles_count}")
                print(f"   - Scripts: {scripts_count}")
                print(f"   - Images: {images_count}")
                
                if 'browser-dynamic' in content:
                    print("   - ✅ Dynamic styles captured!")
            else:
                print("❌ index.html not found in output directory")
        else:
            print("❌ Downloader process failed")
            
    except Exception as e:
        print(f"❌ Error during test: {e}")

if __name__ == "__main__":
    if len(sys.argv) > 1:
        test_download(sys.argv[1])
    else:
        # Test with a simple site as default
        test_download("https://example.com")
