import os,json,logging,boto3
logger=logging.getLogger(); logger.setLevel(logging.INFO)
ses=boto3.client("ses")
def lambda_handler(event,context):
    detail=event.get("detail",event); sender=os.environ.get("SES_FROM_ADDRESS","")
    if not sender: logger.warning("SES_FROM_ADDRESS not configured; notification not sent"); return {"sent":False,"reason":"SES_FROM_ADDRESS not configured"}
    # Patient email is looked up from RDS to avoid putting PII on EventBridge.
    import pymysql
    ssm=boto3.client("ssm"); sm=boto3.client("secretsmanager"); prefix=os.environ.get("SSM_PREFIX","/medislot/dev").rstrip("/")+"/db"
    def param(k): return ssm.get_parameter(Name=f"{prefix}/{k}",WithDecryption=True)["Parameter"]["Value"]
    secret=json.loads(sm.get_secret_value(SecretId=param("secret-arn"))["SecretString"])
    conn=pymysql.connect(host=param("endpoint"),port=int(param("port")),user=param("username"),password=secret["password"],database=param("name"),cursorclass=pymysql.cursors.DictCursor,connect_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT email,name FROM patients WHERE patient_id=%s",(detail.get("patientId"),)); patient=cur.fetchone()
        if not patient or not patient.get("email"): logger.warning("No patient email for offer notification"); return {"sent":False,"reason":"patient email unavailable"}
    finally: conn.close()
    expires=detail.get("expiresAt","15 minutes from now")
    ses.send_email(Source=sender,Destination={"ToAddresses":[patient["email"]]},Message={"Subject":{"Data":"A MediSlot appointment is available"},"Body":{"Text":{"Data":f"Hello {patient.get('name') or 'there'}, a slot is available for you. Please accept your waitlist offer before {expires}."}}})
    return {"sent":True}
