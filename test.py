import requests

params = {
  'authorization': '{your_auth_key}',
  'message_id': '42726',
  'numbers': '9999999999',
  'variables_values': 'value1|value2'
}
response = requests.get('https://www.fast2sms.com/dev/whatsapp', params=params)
print(response.text)
# template: payment_completed | sender: +918097764688
