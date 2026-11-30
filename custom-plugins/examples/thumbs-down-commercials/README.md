# Hand Gesture Commercial Trigger

This plugin can be use to give a thumbs up or thumbs down or other various 
gestures that you set into your webcam to block or unblock live TV commercials. 
Upon first use, it downloads the MediaPipe Gesture Recognizer AI model to locally 
process gestures.

## Instructions

### Prerequisites

1. Have Live Commercial Blocker extension installed and enabled on your browser. 
([installation instructions](/README.md#installation))
1. Have Python 3.13+ installed. ([Python For Beginners](https://www.python.org/about/gettingstarted/))

### Setup

1. Clone this entire repo and open [thumbs-down-commercials.py](thumbs-down-commercials.py) or copy/paste code 
from [thumbs-down-commercials.py](thumbs-down-commercials.py) into your own local python file.
1. pip install [requirements.txt](requirements.txt)
1. Run the python script
1. Navigate over to browser and open Live Commercial Blocker settings
1. Set "MODE OF COMMERCIAL DETECTION" to "Trigger Plugin"
1. Set "WebSocket URL" to "ws://localhost:64145"
1. Click the refresh button if need be
1. Verify you get successful connection to plugin. 
1. Scroll down to plugin settings and set your camera and gesture preferences.
1. Click "Save & Apply"
1. Go to whatever website you like to stream from and set it to full screen
1. Click Ctrl + Shift + F (Firefox: Ctrl + Alt + C) to initiate the extension 
which will then connect to the plugin.
1. Upon first use, the plugin will download the MediaPipe Gesture Recognizer AI
model (should be fast, it isn't very big)
1. After download, gesture towards your camera when there is a commercial to block it!

## Help

If you need any help feel free to reach out on the [extension discord](/README.md#discord) 
or report any issues or enhancement requests on the [issues tab](https://github.com/RG-O/YoutubeOverCommercials/issues)

## Changelog

### Version 1.1.2

- Errors now show a short explanation of what went wrong (like the camera not opening, the camera no longer sending video, or the gesture model failing to download) instead of the plugin quietly stopping
- Errors now stay shown instead of being replaced when the commercial state changes
- A damaged or partly downloaded gesture model is now downloaded again the next time the plugin starts
- Fixed an invalid message from the extension disconnecting the plugin
- More technical error details are now available in the browser console when debug mode is turned on

### Version 1.1.1

- Improved responsiveness by reading the camera and recognizing gestures in the background
- Fixed other Plugin Party Pack plugins being slowed down while the camera is running
