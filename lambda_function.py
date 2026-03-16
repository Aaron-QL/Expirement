import os
import time

# This runs during INIT phase (including PC initialization)
if os.environ.get('FAIL_INIT', 'false').lower() == 'true':
    raise Exception("Intentional init failure for PC testing")

if os.environ.get('HANG_INIT', 'false').lower() == 'true':
    time.sleep(900)  # Block init for 15 min (max Lambda timeout)

def handler(event, context):
    return {"statusCode": 200, "body": "OK"}
