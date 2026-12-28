import os
import sys
import json
import traceback
import dataclasses

sys.path.append(os.path.join(os.path.dirname(os.path.realpath(__file__)), '..', 'lib'))
import anycubic_cloud

# Another printer's certificates, to check its firmware from off the printer
CERTS_VARIABLES = ('CERTS_CACRT', 'CERTS_DEVICECRT', 'CERTS_DEVICEPK')


class CheckUpdateProgram:

    def __init__(self):
        self.cloud_config = anycubic_cloud.read_cloud_config()

    def get_latest_update(self, model_code=None, current_version=None):
        self.firmware_version = anycubic_cloud.read_firmware_version()
        self.model_id = anycubic_cloud.read_model_id()

        uses_other_certs = all(name in os.environ for name in CERTS_VARIABLES)
        if uses_other_certs:
            cert_path = '/tmp/rinkhals/certs'

            os.makedirs(cert_path, exist_ok=True)
            self.cloud_config = dataclasses.replace(self.cloud_config, cert_path=cert_path)

            with open(f'{cert_path}/caCrt', 'w') as f:
                f.write(os.environ['CERTS_CACRT'])
            with open(f'{cert_path}/deviceCrt', 'w') as f:
                f.write(os.environ['CERTS_DEVICECRT'])
            with open(f'{cert_path}/devicePk', 'w') as f:
                f.write(os.environ['CERTS_DEVICEPK'])

        if model_code:
            if model_code == 'K2P':
                self.model_id = '20021'
                self.firmware_version = '3.1.4'
            elif model_code == 'K3':
                self.model_id = '20024'
                self.firmware_version = '2.4.0.4'
            elif model_code == 'KS1':
                self.model_id = '20025'
                self.firmware_version = '2.5.3.5'
            elif model_code == 'K3M':
                self.model_id = '20026'
                self.firmware_version = '2.4.6.5'
            elif model_code == 'K3V2':
                self.model_id = '20027'
                self.firmware_version = '1.0.5.8'
            elif model_code == 'KS1M':
                self.model_id = '20029'
                self.firmware_version = '0.1.2.3'
            elif model_code.isdigit():
                self.model_id = model_code
                self.firmware_version = '1.2.3.4'
            else:
                return None
            
        if current_version:
            self.firmware_version = current_version

        uses_own_identity = not model_code and not uses_other_certs
        route = anycubic_cloud.pick_route(uses_own_identity)
        target = anycubic_cloud.ota_target(route, self.cloud_config, self.model_id, anycubic_cloud.OtaPurpose.UI)
        answer = anycubic_cloud.query_ota(target, self.cloud_config, self.firmware_version)
        if answer.error:
            return (None, answer.error)
        return (json.dumps(answer.data) if answer.data else '', None)

    def main(self):
        model_code = os.environ.get('MODEL_CODE')
        current_version = os.environ.get('CURRENT_VERSION')

        args = sys.argv
        if len(args) > 1:
            model_code = args[1]
        if len(args) > 2:
            current_version = args[2]

        (result, error) = self.get_latest_update(model_code, current_version)

        if not error:
            if result:
                print(result)
            sys.exit(0)
        else:
            sys.exit(1)


if __name__ == "__main__":
    try:
        program = CheckUpdateProgram()
        program.main()
    except Exception as e:
        print(traceback.format_exc())
        sys.exit(1)
